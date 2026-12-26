"""What an in-progress, explicitly scoped retry can still do with its input RunState."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypeVar

from .._tool_identity import get_tool_approval_item_call_id
from .._tool_invocation import tool_output_identity
from ..agent_tool_state import (
    _AgentToolResumeCheckpoint,
    _IssuedApproval,
    _retire_agent_tool_resume,
    get_agent_tool_state_scope,
    peek_agent_tool_run_result,
    record_agent_tool_run_result,
)
from ..exceptions import _detach_data_redacted_error_traceback
from ..items import HandoffOutputItem, RunItem, ToolApprovalItem, ToolCallOutputItem
from ..result import RunResult, RunResultStreaming
from ..run_state import RunState
from ..tool_context import ToolContext
from ._asyncio_progress import follow_tool_progress, wait_for_owned_tasks
from .run_cancellation import (
    _current_owner,
    _Delegation,
    _finish_after_cancellation,
    _in_run_scope,
    _Owner,
    _raise_if_stopped,
    _run_in_scope,
    _scope,
)
from .run_steps import NextStepInterruption, ProcessedResponse
from .tool_planning import _dedupe_tool_call_items
from .tool_use_tracker import _child_still_waiting, _ToolExecutions

if TYPE_CHECKING:
    from ..tool import ComputerTool

_T = TypeVar("_T")


class _StreamResponse:
    """Join a delegated stream or the portion of a retry settling a saved response.

    A save can itself report cancellation. The reader needs to observe that outcome
    even if the run task succeeded. Leave the wrapper alive to deliver both.
    """

    def __init__(
        self, permit: asyncio.Future[None] | None = None, *, parent: _Owner | None = None
    ) -> None:
        self._permit = permit
        self._parent = parent
        self._saving: asyncio.Task[Any] | None = None
        self._worker: _Owner | None = None
        if parent is not None:
            self._worker = _Owner("stream_worker", saves=parent.saves)
            self._worker.delegation = parent.delegation

    @property
    def delegated(self) -> bool:
        return self._parent is not None

    async def run(self, work: Callable[[], Awaitable[None]]) -> None:
        assert self._worker is not None
        await _run_in_scope(work, self._worker, self._parent)

    @property
    def active(self) -> bool:
        return self._parent is not None or (
            self._permit is not None and (not self._permit.done() or self._permit.cancelled())
        )

    def cancel(self, result: RunResultStreaming) -> None:
        if self._parent is not None and self._parent.cancelled:
            # The tool already forwards this stop to the active worker. Repeating it
            # through the reader can interrupt the next pre-stop hook.
            return
        if self._saving is not None:
            # The save may itself call cancel. Keep cancellation at the waiter's boundary.
            self._saving.cancel()
            return
        if self._worker is not None:
            # A subscriber can stop just the child, including between the loop and the save.
            self._worker.cancel(self)
            return
        task = result._sandbox_wrapped_run_loop_task
        if task is None:
            task = result.run_loop_task
        if task is not None:
            task.cancel()

    async def save_and_release(self, close: Callable[[], Awaitable[None]]) -> None:
        # A delegated loop and its later save have one cancellation decision.
        if self._worker is None:
            self._worker = _Owner("stream_worker", saves="ordinary")
        self._worker.phase = "persisting"
        waiter = asyncio.current_task()

        async def release() -> None:
            self._saving = waiter
            await close()

        try:
            await self.run(release)
        finally:
            self._saving = None

    async def finish(
        self, result: RunResultStreaming, release: Callable[[], Awaitable[None]], *, cancelled: bool
    ) -> None:
        """Join even if the reader was cancelled while waiting for events."""

        async def finish() -> None:
            # The sandbox wrapper could have been cancelled before it awaited the actual run.
            for task in (result.run_loop_task, result._sandbox_wrapped_run_loop_task):
                if task is None:
                    continue
                if not task.done():
                    await wait_for_owned_tasks((task,))
                if not task.cancelled() and (error := task.exception()) is not None:
                    # The reader may be unwinding without checking the outcome.
                    _detach_data_redacted_error_traceback(error)
            if self._permit is not None and self.active and result._state is not None:
                # A drained result must checkpoint the same decision as the retry input.
                result._state = copy(result._state)
                result._last_processed_response = result._state._last_processed_response
            try:
                await release()
            except BaseException as error:
                if not cancelled:
                    raise
                # Waiting on a cancelled reader's behalf can't change what it reports.
                _detach_data_redacted_error_traceback(error)

        # Distinguish reader cancellation from a cancellation reported by cleanup.
        settled = asyncio.create_task(finish())
        try:
            await wait_for_owned_tasks((settled,))
        except asyncio.CancelledError:
            await _finish_after_cancellation(settled, lambda: self.cancel(result))
            if not cancelled:
                raise
        finally:
            self._parent = None
            self._worker = None
        settled.result()


class _ResponseOwner(_Owner):
    """Join work owed by a saved response, then resume ordinary cancellation."""

    def __init__(self, state: RunState, stream: RunResultStreaming | None) -> None:
        super().__init__("callback" if stream is None else "stream_worker", saves="ordinary")
        self.state = state
        loop = asyncio.get_running_loop()
        self.ready_for_new_turn: asyncio.Future[None] = loop.create_future()
        self.start_new_turn: asyncio.Future[None] = loop.create_future()
        if stream is not None:
            stream._stream_work = _StreamResponse(self.start_new_turn)

    async def wait_for_run(self, task: asyncio.Task[Any]) -> None:
        await follow_tool_progress(
            (task,),
            asyncio.wait((task, self.ready_for_new_turn), return_when=asyncio.FIRST_COMPLETED),
        )
        if self.start_new_turn.cancelled():
            # The run withdrew. It may be releasing its workspace.
            await wait_for_owned_tasks((task,))
        elif not task.done():
            # This waiter can now transfer cancellation directly to ordinary work.
            self.start_new_turn.set_result(None)

    async def request_new_turn(self) -> None:
        self.ready_for_new_turn.set_result(None)
        try:
            # Cancellation here withdraws the request synchronously.
            await self.start_new_turn
        finally:
            if not self.start_new_turn.cancelled():
                _scope.set(None)


def _run_with_response_owner(
    state: RunState | None, work: Callable[[], Awaitable[_T]]
) -> Awaitable[_T]:
    """Keep the whole run in one task so later turns inherit ContextVar changes."""
    if state is not None and not _in_run_scope() and state._owes_response_work():
        return _run_in_scope(work, _ResponseOwner(state, None))
    return work()


def _stream_loop(
    state: RunState | None, stream: RunResultStreaming, work: Callable[[], Awaitable[None]]
) -> Callable[[], Awaitable[None]]:
    """Capture an explicit agent tool dispatch before masking the caller's run scope."""
    parent = _current_owner()
    if parent is not None and parent.role == "primary" and parent.delegation is not None:
        stream._stream_work = response = _StreamResponse(parent=parent)
        return lambda: response.run(work)
    if state is not None and state._owes_response_work():
        recovery = _ResponseOwner(state, stream)
        return lambda: _run_in_scope(work, recovery)
    return work


async def _join_owned_work(
    result: RunResult | RunResultStreaming | None = None, *, state: RunState | None = None
) -> None:
    if (owner := _current_owner()) is not None:
        await owner.drain_children()
        delegation = owner.delegation
        if (
            delegation is not None
            and state is not None
            and result is not None
            and result.interruptions
        ):
            result._issued_approval = _IssuedApproval(state)
            delegation.parked = result
        if (progress := owner.resume) is not None:
            owner.resume = None
            progress.finish(delegation.context if delegation is not None else None, result)


async def _begin_ordinary_turn(state: RunState | None) -> bool:
    owner = _current_owner()
    if not isinstance(owner, _ResponseOwner) or state is not owner.state:
        return False

    if isinstance(owner.state._current_step, NextStepInterruption):
        return False
    await _join_owned_work()
    _raise_if_stopped()
    await owner.request_new_turn()
    return True


class _ResumePlan:
    """Keep an existing approval or accepted response actionable even if the batch fails."""

    def __init__(self, state: RunState, response: ProcessedResponse) -> None:
        self._state = state
        self.response = response
        self.prepared_transfer = response._prepared_transfer
        self.retained_prefix = response._pending_publication == "response"
        self.checkpoint_checks: Callable[[RunState, ProcessedResponse], bool] | None = None
        self.local_requests: dict[str, ToolApprovalItem] = {}
        self._from_child: dict[str, set[ToolApprovalItem]] = {}
        self.delegations: list[_Delegation] = []
        self.executions: _ToolExecutions | None = None

    def retain_server_items(self, skipped: set[int]) -> None:
        # Keep the same validated prefix that the tool batch will return.
        # The plan may need it even if the first LLM hook never returns.
        self.response.new_items = _dedupe_tool_call_items(
            existing_items=self._state._generated_items,
            new_items=self.response.new_items,
            skipped_raw_item_ids=skipped,
        )
        self._state._generated_items.extend(self.response.new_items)
        self.retained_prefix = True

    def retain_checks(self) -> bool:
        # Planning can issue a request before there's a batch. Once there is
        # one, its cutoff applies to new requests and their verdicts together.
        return self.checkpoint_checks is None or self.checkpoint_checks(self._state, self.response)

    def issue(self, item: ToolApprovalItem) -> None:
        key = get_tool_approval_item_call_id(item)
        if key is not None and key not in self.local_requests and self.retain_checks():
            self.local_requests[key] = item
            self.replace_requests(set(), [item])

    def bind(self, child: str, item: ToolApprovalItem) -> None:
        self._from_child.setdefault(child, set()).add(item)

    def replace_requests(
        self, previous: set[ToolApprovalItem], current: list[ToolApprovalItem]
    ) -> None:
        step = self._state._current_step
        if not (previous or current) or not isinstance(step, NextStepInterruption):
            return
        remaining: list[ToolApprovalItem] = []
        for item in step.interruptions:
            if item in previous:
                remaining.extend(current)
                current = []
            else:
                remaining.append(item)
        remaining.extend(current)
        self._state._current_step = replace(step, interruptions=remaining)

    def finish(
        self,
        result: RunResult | RunResultStreaming | None,
        computer_tools: dict[ComputerTool[Any], ComputerTool[Any]],
    ) -> bool:
        # The batch has closed admission. A handler may have supplied a receipt
        # even though a subscriber never delivered the child's first question.
        scope = self._state._agent_tool_state_scope_id
        context = self._state._context
        missing = unusable = False
        for child in self.delegations:
            call = child.context.tool_call
            if call is None or scope != get_agent_tool_state_scope(child.context):
                continue
            invocation = (
                context._tool_invocations.get(call.call_id) if context is not None else None
            )
            answered = invocation is not None and invocation.completed
            pending = peek_agent_tool_run_result(call, scope_id=scope)
            if pending is None and not answered and result is None and child.parked is not None:
                pending = child.parked
                record_agent_tool_run_result(call, pending, scope_id=scope)
            if isinstance(pending, _AgentToolResumeCheckpoint) and pending.continuation != "spent":
                step = pending.state._current_step
                current = step.interruptions if isinstance(step, NextStepInterruption) else []
                unusable |= not answered and pending.continuation == "lost_result"
            elif isinstance(pending, (RunResult, RunResultStreaming)):
                current = pending.interruptions
                unusable |= not answered and pending._lost_child_result
            else:
                current = []
                missing |= not answered
            # An interrupted delegate can pass on a question without returning a result.
            # Check the decision on the agent that issued it, as in resume planning.
            if (
                current
                and not answered
                and result is None
                and self.executions is not None
                and _child_still_waiting(self._state, pending)
            ):
                self.executions.record(call, "awaiting_approval")
            previous = self._from_child.pop(call.call_id, set())
            if current and (outer := self.local_requests.get(call.call_id)) is not None:
                # The first child question supersedes the authorization to start this delegate.
                previous.add(outer)
            self.replace_requests(previous, current)

        if (
            result is None
            and self.response is self._state._last_processed_response
            and isinstance(step := self._state._current_step, NextStepInterruption)
        ):
            # This input now owns the changed questions. Don't edit responses
            # shared with other checkpoints just to describe this failure.
            # The provider will dispose this turn's computer. A retry needs its configured tool.
            retry = replace(
                self.response,
                interruptions=list(step.interruptions),
                computer_actions=[
                    replace(action, computer_tool=computer_tools[action.computer_tool])
                    if action.computer_tool in computer_tools
                    else action
                    for action in self.response.computer_actions
                ],
            )
            retry._prepared_transfer = self.prepared_transfer
            retry._pending_publication = "response" if self.retained_prefix else "outputs"
            self._state._last_processed_response = retry
        if unusable:
            # Another approval may still need the child's records. Preserve them
            # and close each checkpoint that would depend on that child.
            self._state._terminal_unrecoverable = True
            if result is not None and result.interruptions:
                result._lost_child_result = True
            return True
        # This plan's own executed-call guard handles a directly missing answer.
        return missing


class _ResumeProgress:
    """Check that the input state still accounts for dispatched work."""

    def __init__(self, state: RunState) -> None:
        self.state = state
        self.computer_tools: dict[ComputerTool[Any], ComputerTool[Any]] = {}
        self.required_outputs: set[tuple[str, str]] | None = None
        self._partial_outputs: set[tuple[str, str]] | None = None
        self._needs_checkpoint = False
        self._plan: _ResumePlan | None = None

    @property
    def plan(self) -> _ResumePlan | None:
        if (
            self.required_outputs is not None
            or not isinstance(step := self.state._current_step, NextStepInterruption)
            or (response := self.state._last_processed_response) is None
        ):
            return None
        if self._plan is None or self._plan.response is not response:
            if (
                not step.interruptions
                and response._pending_publication is None
                and not response.has_tools_or_approvals_to_run()
            ):
                return None
            self._plan = _ResumePlan(self.state, response)
        return self._plan

    def record_transfer(self, item: HandoffOutputItem, *, requires_input_change: bool) -> None:
        if (plan := self.plan) is not None:
            if requires_input_change:
                self._needs_checkpoint = True
            else:
                plan.prepared_transfer = item

    def start_turn(self) -> None:
        self.computer_tools.clear()
        if self.required_outputs:
            self._needs_checkpoint = True
        self.required_outputs = set()
        self._plan = None

    def record_history(self, *, pending_interruption: bool) -> None:
        if pending_interruption:
            # An unanswered call in retry input needs its approval plan.
            self._needs_checkpoint = self.required_outputs is not None
        else:
            # A partial history closes admission while producers can still be unwinding.
            if self._partial_outputs is None:
                self.required_outputs = None
            self._needs_checkpoint = False

    def record_partial_history(self, items: list[RunItem]) -> None:
        self._partial_outputs = {
            key
            for item in items
            if isinstance(item, ToolCallOutputItem)
            and (key := tool_output_identity(item.raw_item)) is not None
        }

    def finish(
        self, delegation: ToolContext | None, result: RunResult | RunResultStreaming | None
    ) -> None:
        # The owner has now joined every producer, including those stopped at cutoff.
        # A delivered stream already shares its state with the new approval checkpoint.
        if not isinstance(result, RunResultStreaming) and (
            self._needs_checkpoint
            or (
                self.required_outputs
                and not self.required_outputs.issubset(self._partial_outputs or ())
            )
        ):
            self.state._terminal_unrecoverable = True
        _retire_agent_tool_resume(
            delegation,
            self.state,
            lost_child=self._plan is not None and self._plan.finish(result, self.computer_tools),
            finished=(
                self.state._terminal_unrecoverable
                or self.state._handoff_guardrails_pending
                or (result is not None and not result.interruptions)
            ),
        )
