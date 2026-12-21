"""Cancellation for scoped non-streaming runs and consumers settling their saved work."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NoReturn, ParamSpec, TypeAlias, TypeVar

from ..exceptions import (
    _await_data_redacted_error_boundary,
    _data_redacted_cancellation_source,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _prepare_data_redacted_error,
)
from ._asyncio_progress import wait_for_owned_tasks

if TYPE_CHECKING:
    from ..items import ToolApprovalItem
    from ..result import RunResult, RunResultStreaming
    from ..run_context import RunContextWrapper
    from ..run_state import RunState
    from ..tool_context import ToolContext
    from .resume_progress import _ResumePlan, _ResumeProgress

_T = TypeVar("_T")
_P = ParamSpec("_P")
_RunRole = Literal["primary", "agent_tool", "callback", "stream_worker"]
_SavePolicy = Literal["ordinary", "skip_on_stop", "protected"]
_Phase = Literal["running", "persisting", "persisting_interrupted", "protected"]
_ResultPhase = Literal["validating", "reporting"]


@dataclass(eq=False)
class _Callback:
    """A scheduled task whose coordinator decides when to interrupt it."""

    parent: _Owner | _Callback
    stop_policy: Literal["no_result", "allow_result"] | None = None
    phase: Literal["running", "interrupted"] | _ResultPhase = "running"
    invocation: _ToolProducer | None = None
    worker_failed: Callable[[], bool] | None = None

    @property
    def cancelled(self) -> bool:
        # Selection is synchronous even when a shield waiter has yet to forward the stop.
        if self.phase == "validating":
            return _result_discarded(self)
        return self.stop_policy is not None or self.parent.cancelled

    def accept_stop(self) -> bool:
        first = self.phase != "interrupted"
        self.phase = "interrupted"
        return first

    @property
    def settling(self) -> bool:
        source: _Callback | _Owner = self
        while isinstance(source, _Callback):
            if source.stop_policy == "allow_result":
                return True
            source = source.parent
        return False


def _result_discarded(source: _Callback | _Owner | None = None) -> bool:
    if source is None:
        source = _stop_source()
    # A local deadline or sibling failure leaves the current run a chance to use a result.
    while isinstance(source, _Callback):
        if source.stop_policy == "no_result":
            return True
        source = source.parent
    if source is None:
        return False
    from .guardrails import input_guardrail_rejection

    return source.cancelled or input_guardrail_rejection() is not None


def _forwarded_stop(owner: _Owner) -> object:
    """Identify the selected stop, even if an intermediate waiter hasn't resumed."""
    from .guardrails import input_guardrail_rejection

    origin: object = owner
    source: _Owner | _Callback | None = owner
    while source is not None:
        if isinstance(source, _Owner):
            if source is not owner and source.can_save_after_stop:
                break
            if source._received_stop is not None:
                origin = source._received_stop
            elif source is _scope.get() and (veto := input_guardrail_rejection()) is not None:
                # The tool and its enclosing turn can forward the same veto separately.
                origin = veto
        elif source.phase == "validating" and not source.cancelled:
            # The check can spend its own deadline while a stopped sibling waits for its verdict.
            break
        elif source.stop_policy is not None:
            origin = source
        source = source.parent
    return origin


@dataclass
class _Delegation:
    """Keep an issued child question until the outer invocation reports its outcome."""

    context: ToolContext
    parked: RunResult | RunResultStreaming | None = None


class _Owner:
    """Keep a run's resources alive until its scheduled tasks and nested runs settle."""

    def __init__(self, role: _RunRole = "primary", *, saves: _SavePolicy = "skip_on_stop") -> None:
        self.task: asyncio.Task[Any] | None = None
        self.phase: _Phase = "running"
        self.role: _RunRole = role
        self.saves = saves
        self.callbacks: dict[asyncio.Future[Any], _Callback] = {}
        self.parent: _Owner | _Callback | None = None
        self._received_stop: object | None = None
        self.children: dict[asyncio.Future[Any], _Owner] = {}
        self.invocation: _ToolProducer | None = None
        self.delegation: _Delegation | None = None
        self.resume: _ResumeProgress | None = None

    @property
    def cancelled(self) -> bool:
        if self.can_save_after_stop:
            return False
        return self._received_stop is not None or (
            self.parent is not None and self.parent.cancelled
        )

    @property
    def follows_parent_verdict(self) -> bool:
        return self.parent is not None and self.phase == "running"

    @property
    def can_save_after_stop(self) -> bool:
        return self.saves == "ordinary" and self.phase in ("persisting", "persisting_interrupted")

    def accept_stop(self, signal: object | None = None) -> bool:
        if signal is None:
            signal = _forwarded_stop(self)
        if signal is self._received_stop:
            return False
        interrupt = self.phase == "persisting" or (
            self.phase == "running" and self._received_stop is None
        )
        self._received_stop = signal
        if self.phase == "persisting":
            self.phase = "persisting_interrupted"
        return interrupt

    def cancel(self, signal: object) -> None:
        # A reentrant run controls interruption of the shared task until it returns.
        if self.accept_stop(signal) and self.task is not None and self.task not in self.children:
            _record_tool_interrupt(self)
            self.task.cancel()
        _close_tool_results(self)
        for child in self.children.values():
            # Let a callback's waiter send its first stop to the child.
            if child.parent is self or child._received_stop is not None:
                child.cancel(signal)

    async def wait_for_run(self, task: asyncio.Task[Any]) -> None:
        await wait_for_owned_tasks((task,))

    async def drain_children(self) -> None:
        """Join the work this run scheduled before recovery or resource release."""
        while pending := self.children.keys() | self.callbacks.keys():
            for task in pending:
                _stop_task(task)
            try:
                await wait_for_owned_tasks(pending)
            except asyncio.CancelledError:
                if not self.cancelled:
                    raise

    async def run(
        self,
        parent: _Owner | _Callback | None,
        work: Callable[_P, Awaitable[_T]],
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _T:
        task = asyncio.current_task()
        assert task is not None
        self.parent = parent
        self.invocation = parent.invocation if parent is not None else None
        owner = _scope.get() if isinstance(parent, _Callback) else parent
        if owner is not None and owner.phase == "protected":
            raise asyncio.CancelledError
        if self.phase == "persisting" and owner is not None:
            # A stream still owes release. A stop already delivered to the tool must not
            # interrupt that release when a second waiter forwards the same request.
            if owner._received_stop is not None:
                self._received_stop = owner._received_stop
        elif self.cancelled:
            raise asyncio.CancelledError
        self.task = task
        if owner is not None:
            owner.children[task] = self

            if owner.saves == "ordinary":
                self.saves = "ordinary"
        token = _scope.set(self)
        try:
            try:
                result = await work(*args, **kwargs)
            finally:
                await self.drain_children()
            # The tool batch or stream reader decides whether to accept its worker's result.
            if self.role in ("primary", "callback"):
                _raise_if_stopped()
            return result
        finally:
            self.phase = "protected"
            _scope.reset(token)
            if owner is not None:
                del owner.children[task]
                # Don't interrupt the caller's finalizer again after a same-task run.
                _accept_current_stop()
            self.task = None


_scope: ContextVar[_Owner | None] = ContextVar("run_scope", default=None)


def _stop_source() -> _Owner | _Callback | None:
    # Application tasks can inherit our context without joining the run.
    owner = _scope.get()
    if owner is None or (task := asyncio.current_task()) is None:
        return None
    return owner if owner.task is task else owner.callbacks.get(task)


def _is_registered_callback(task: asyncio.Future[Any]) -> bool:
    owner = _scope.get()
    return owner is not None and task in owner.callbacks


def _in_run_scope() -> bool:
    return _stop_source() is not None


def _active_resume() -> _ResumeProgress | None:
    if (owner := _scope.get()) is not None and owner.resume is not None and _in_run_scope():
        return owner.resume
    return None


def _resume_for(subject: RunState | RunContextWrapper | None) -> _ResumeProgress | None:
    if subject is not None and (resume := _active_resume()) is not None:
        if subject is resume.state or subject is resume.state._context:
            return resume
    return None


def _resume_plan_for(subject: RunState | RunContextWrapper | None) -> _ResumePlan | None:
    return resume.plan if (resume := _resume_for(subject)) is not None else None


def _issued_approval(context: RunContextWrapper, item: ToolApprovalItem) -> ToolApprovalItem:
    if (plan := _resume_plan_for(context)) is not None:
        plan.issue(item)
    return item


def _record_retained_history(state: RunState[Any, Any], *, pending_interruption: bool) -> None:
    if (resume := _resume_for(state)) is not None:
        resume.record_history(pending_interruption=pending_interruption)


def _accept_current_stop() -> None:
    """Record a stop received from an awaited child before the caller starts unwinding."""
    if (source := _stop_source()) is not None and source.cancelled:
        source.accept_stop()


def _run_with_cancellation(
    work: Callable[[], Awaitable[_T]], *, parent: _Owner | None = None
) -> Coroutine[Any, Any, _T]:
    """Wait for a directly awaited, non-streaming run to finish cleanup on cancellation.

    A stopped root or delegated agent skips new sandbox saves. Unsaved changes can be lost.

    Wait for the Runner's tasks and tool workers. Application background tasks are untracked.

    A tool that never returns or a blocked finalizer can keep this call waiting indefinitely.

    If a pending MCP check can block disposal, use a separate connection or a request timeout.
    """
    # Keep the callback and the root task inside the Runner's redaction boundary.
    return _await_data_redacted_error_boundary(lambda: _run_in_scope(work, _Owner(), parent))


async def _run_in_scope(
    work: Callable[[], Awaitable[_T]], owner: _Owner, parent: _Owner | None = None
) -> _T:
    async def run() -> tuple[_T] | BaseException:
        try:
            return (await owner.run(parent, work),)
        except BaseException as error:
            # Deliver the same exception a direct caller could catch, including SystemExit.
            _detach_data_redacted_error_traceback(error)
            return error

    root = asyncio.create_task(run())
    try:
        await owner.wait_for_run(root)
    except asyncio.CancelledError:
        await _finish_after_cancellation(root, lambda: owner.cancel(object()))
        if owner.role != "stream_worker":
            raise
        # The stream was asked to stop. The reader still needs the actual outcome.
    result = await root
    if isinstance(result, BaseException):
        _reraise_redacted_task_cancellation(result)
        raise result
    return result[0]


async def _finish_after_cancellation(task: asyncio.Task[Any], stop: Callable[[], None]) -> None:
    """Forward each request to the owner until its task has released its resources."""
    while not task.done():
        stop()
        try:
            await wait_for_owned_tasks((task,))
        except asyncio.CancelledError:
            continue
    if not task.cancelled() and (error := task.exception()) is not None:
        _detach_data_redacted_error_traceback(error)


def _create_callback_task(work: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
    owner = _scope.get()
    parent = _stop_source()
    if owner is None or parent is None:
        return asyncio.create_task(work)
    callbacks = owner.callbacks
    callback = _Callback(parent, invocation=parent.invocation)
    started = False

    async def run() -> _T:
        nonlocal started
        started = True
        # Eager tasks can reach cleanup before create_task returns.
        task = asyncio.current_task()
        assert task is not None
        callbacks[task] = callback
        return await work

    def unregister(task: asyncio.Task[_T]) -> None:
        del callbacks[task]
        # Cancellation before the first step leaves the wrapped coroutine unawaited.
        if not started:
            work.close()

    # A task can restore its original traceback each time its result is read.
    task = asyncio.create_task(_await_data_redacted_error_boundary(run))
    callbacks[task] = callback
    task.add_done_callback(unregister)
    if callback.cancelled and _result_discarded(callback):
        # Deliver the stop to late completion hooks even if their waiter was already notified.
        task.get_loop().call_soon(_stop_task, task)
    return task


def _stop_task(
    task: asyncio.Future[Any],
    *,
    owner: _Owner | None = None,
    allow_result: bool = False,
    interrupt: Literal["once", "deadline"] | None = "once",
) -> None:
    """Select a task for stopping. Let an active run control its own interruption."""
    if task.done():
        return
    if owner is None:
        owner = _scope.get()
    if owner is not None:
        callback = owner.callbacks.get(task)
        if callback is not None:
            if callback.stop_policy is None or not allow_result:
                callback.stop_policy = "allow_result" if allow_result else "no_result"
            # A required check can still use its child's verdict.
            if not callback.cancelled or interrupt is None:
                return
        if (child := owner.children.get(task)) is not None:
            if interrupt is not None:
                # Only a model deadline explicitly requests a second notification here.
                signal = object() if interrupt == "deadline" else _forwarded_stop(child)
                child.cancel(signal)
            return
        if callback is not None:
            if callback.phase == "reporting" and not _result_discarded(callback):
                return
            if callback.worker_failed is not None and callback.worker_failed():
                # The stop still bars new work. Let the waiter report the worker's existing error.
                return
            if not callback.accept_stop() and interrupt != "deadline":
                return
            _record_tool_interrupt(callback)
    if interrupt is not None:
        task.cancel()


async def _await_tool_worker(work: Awaitable[_T], *, failed: Callable[[], bool]) -> _T:
    """Expose a finished worker's failure until its SDK waiter has consumed it."""
    waiter = _stop_source()
    if not isinstance(waiter, _Callback):
        return await work
    waiter.worker_failed = failed
    try:
        return await work
    finally:
        waiter.worker_failed = None


def _close_tool_results(owner: _Owner | None = None) -> None:
    """Revoke the batch's remaining permission to settle results."""
    if owner is None:
        owner = _scope.get()
        if owner is None or not _in_run_scope():
            return
    # A category can finish waiting before another one returns a resource.
    # Stop outstanding checks without cancelling the independent input verdict.
    selected = [task for task, callback in owner.callbacks.items() if callback.settling]
    for task in selected:
        _stop_task(task, owner=owner)


async def _cancel_and_drain_turn_tasks(*tasks: asyncio.Task[Any]) -> None:
    """Cancel pending turn tasks once and observe their cleanup before returning."""
    for task in tasks:
        _stop_task(task)
    await _drain_cancelled_tasks(*tasks)


async def _drain_cancelled_tasks(*tasks: asyncio.Future[Any], preserve_error: bool = False) -> None:
    """Wait through repeated scoped stops, optionally keeping the caller's original error."""
    drain = asyncio.gather(*tasks, return_exceptions=True)
    if not _in_run_scope():
        await drain
        return
    try:
        await wait_for_owned_tasks((drain,))
    except asyncio.CancelledError:
        while not drain.done():
            try:
                await wait_for_owned_tasks((drain,))
            except asyncio.CancelledError:
                continue
        if not preserve_error:
            raise


def _await_task_result(task: asyncio.Future[_T]) -> Awaitable[_T]:
    """Leave cancellation and late error reporting to the caller in a scoped run."""
    if not _in_run_scope():
        return asyncio.shield(task)
    return _scoped_task_result(task)


async def _await_callback(task: asyncio.Future[_T]) -> _T:
    """Let the coordinator route a scoped stop through any run active in this callback."""
    if _in_run_scope() and not task.done():
        await wait_for_owned_tasks((task,))
    return await task


async def _scoped_task_result(task: asyncio.Future[_T]) -> _T:
    # Python 3.14 reports late shielded errors before the SDK can handle them.
    pending = not task.done()
    if pending:
        await wait_for_owned_tasks((task,))
    return _task_result(task, shielded_pending=pending)


def _task_result(task: asyncio.Future[_T], *, shielded_pending: bool = False) -> _T:
    """Count a child's cancellation as delivered if its waiter was already stopping."""
    try:
        return task.result()
    except asyncio.CancelledError as error:
        _accept_current_stop()
        if not shielded_pending or _is_error_data_redacted(error):
            raise
        _reraise_redacted_task_cancellation(error)
    # Like shield, cancel the pending waiter without copying the child's reason.
    raise asyncio.CancelledError


async def _cancel_and_await_task(task: asyncio.Task[_T]) -> _T:
    """Retrieve a child's outcome while its caller is already handling cancellation."""
    _stop_task(task, allow_result=_stop_allows_result())
    if _in_run_scope():
        await _drain_cancelled_tasks(task, preserve_error=True)
    return await task


def _reraise_redacted_task_cancellation(error: BaseException) -> None:
    if sys.version_info < (3, 11):
        if (source := _data_redacted_cancellation_source(error, nested=True)) is not None:
            raise _prepare_data_redacted_error(source) from None


def _stop_requested() -> bool:
    source = _stop_source()
    return source is not None and source.cancelled


def _recovery_stopped() -> bool:
    """Keep the original error on cancellation, but propagate a rejected turn before recovery."""
    source = _stop_source()
    return source is not None and _dispatch_stopped(source)


def _raise_if_stopped(*, settling_tool: bool = False) -> None:
    """Check immediately before dispatching work that can run ahead of its waiter."""
    source = _stop_source()
    if source is not None and _dispatch_stopped(source, settling_tool=settling_tool):
        _deliver_stop(source)


def _dispatch_stopped(source: _Owner | _Callback, *, settling_tool: bool = False) -> bool:
    """Check cancellation and raise a live veto even in a worker with no event loop."""
    if source.cancelled and (not settling_tool or _result_discarded(source)):
        return True

    from .guardrails import raise_if_input_guardrail_rejected

    if isinstance(source, _Callback) or source.role == "stream_worker":
        # A delegated stream runs the turn in its worker instead of a separate model callback.
        raise_if_input_guardrail_rejected()
    elif source.follows_parent_verdict:
        # A nested coordinator owns its own verdict but still runs on the enclosing turn's behalf.
        raise_if_input_guardrail_rejected(enclosing_only=True)
    return False


def _deliver_stop(recipient: _Owner | _Callback) -> NoReturn:
    recipient.accept_stop()
    _record_tool_interrupt(recipient)
    raise asyncio.CancelledError


@contextmanager
def _callback_admission(
    check: Callable[[], None] | None, *, check_return: bool = True
) -> Iterator[None]:
    """Respect a live stop or guardrail verdict while a callback is suspended."""
    if check is None:
        yield
        return
    check()
    failure: Exception | None = None
    try:
        yield
    except Exception as error:
        failure = error
    # Leave the handler first. A late policy error must not become the context
    # of the original input failure. Caller cancellation propagates directly.
    if check_return or failure is not None:
        check()
    if failure is not None:
        raise failure


def _guarded_callback(
    check: Callable[[], None] | None,
    callback: Callable[_P, Coroutine[Any, Any, _T]],
) -> Callable[_P, Coroutine[Any, Any, _T]]:
    """Recheck inside the scheduled task, before sibling cleanup can change the verdict."""
    if check is None:
        return callback

    async def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        with _callback_admission(check):
            return await callback(*args, **kwargs)

    return invoke


async def _invoke_if_active(
    callback: Callable[_P, Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Check inside the queued task before starting work, leaving completion hooks alone."""
    _raise_if_stopped()
    return await callback(*args, **kwargs)


def _start_if_active(
    callback: Callable[_P, Coroutine[Any, Any, _T]], /, *args: _P.args, **kwargs: _P.kwargs
) -> Coroutine[Any, Any, _T]:
    """Call unscoped hooks in the caller's context. Check scoped hooks in the queued task."""
    if _in_run_scope():
        return _invoke_if_active(callback, *args, **kwargs)
    return callback(*args, **kwargs)


def _current_owner() -> _Owner | None:
    source = _stop_source()
    return source if isinstance(source, _Owner) else None


def _owner_cancelled() -> bool:
    owner = _current_owner()
    return owner is not None and owner.cancelled


def _begin_pre_stop_hook() -> None:
    """Allow one stop in the next hook after its predecessor has finished unwinding."""
    owner = _current_owner()
    if owner is not None and owner.phase == "persisting_interrupted":
        owner.phase = "persisting"


async def _release_all(resources: Iterable[_T], release: Callable[[_T], Awaitable[None]]) -> None:
    """Finish a scoped release even if one resource reports cancellation."""
    cancelled = None
    for resource in resources:
        try:
            await release(resource)
        except asyncio.CancelledError as error:
            if not _in_run_scope():
                raise
            if cancelled is None:
                cancelled = error
    if cancelled is not None:
        raise cancelled


@contextmanager
def _preserve_run_failure(failed: bool) -> Iterator[None]:
    """Keep a scoped run's primary failure if cleanup reports its own cancellation."""
    try:
        yield
    except asyncio.CancelledError:
        if not failed or not _in_run_scope():
            raise


async def _run_cleanup(
    phase: Literal["persisting", "protected"] | None,
    work: Callable[_P, Awaitable[None]],
    /,
    *args: _P.args,
    **kwargs: _P.kwargs,
) -> None:
    """Defer a requested cancellation until the runner has released all its resources."""
    owner = _current_owner()
    if phase is None or owner is None or owner.phase == "protected":
        await work(*args, **kwargs)
        return
    previous = owner.phase
    try:
        owner.phase = "protected" if owner.saves == "protected" else phase
        if owner.phase == "protected":
            # Release can itself need SDK calls, such as returning a lease through MCP.
            from .guardrails import input_guardrail_tool_gate_scope

            release = _Owner(saves="ordinary" if owner.saves == "ordinary" else "skip_on_stop")
            with input_guardrail_tool_gate_scope():
                await release.run(None, work, *args, **kwargs)
        else:
            await work(*args, **kwargs)
    except asyncio.CancelledError:
        if owner.saves != "skip_on_stop" or not owner.cancelled:
            raise
    finally:
        owner.phase = previous


@contextmanager
def _agent_tool_run(context: object) -> Iterator[None]:
    """Identify just the SDK dispatch, excluding the builder, handler and extractor."""
    _raise_if_stopped()
    source = _current_owner()
    if source is None or source.role != "agent_tool":
        yield
        return
    from ..tool_context import ToolContext

    if isinstance(context, ToolContext):
        source.delegation = _Delegation(context)
    source.role = "primary"
    try:
        yield
    finally:
        source.role = "agent_tool"


class _IndependentRunnerScope(AbstractContextManager[None]):
    def __enter__(self) -> None:
        self._token = _scope.set(None)

    def __exit__(self, *exc: object) -> None:
        _scope.reset(self._token)


async def _run_scoped(
    run: Callable[_P, Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """Release each run's descendants before its caller can recover or retry."""
    if _scope.get() is None:
        return await run(*args, **kwargs)
    source = _stop_source()
    if source is None or (isinstance(source, _Owner) and source.phase == "protected"):
        with _IndependentRunnerScope():
            return await run(*args, **kwargs)
    _raise_if_stopped()

    if isinstance(source, _Owner) and source.role == "primary":
        source.role = "callback"
        try:
            result = await run(*args, **kwargs)
        finally:
            source.role = "primary"
        _raise_if_stopped()
        return result

    try:
        return await _Owner("callback", saves="protected").run(source, run, *args, **kwargs)
    except Exception as error:
        # A nested run shouldn't start application recovery after its caller stopped.
        if not source.cancelled:
            raise
        _detach_data_redacted_error_traceback(error)
    _deliver_stop(source)


def _stop_allows_result() -> bool:
    source = _stop_source()
    return source is not None and source.cancelled and not _result_discarded(source)


class _ToolResultCallback(AbstractContextManager[None]):
    """Let each admitted callback finish or receive its own first interruption."""

    def __init__(self, phase: _ResultPhase) -> None:
        self._phase = phase

    def __enter__(self) -> None:
        _raise_if_stopped(settling_tool=True)
        source = _stop_source()
        if isinstance(source, _Callback) and source.phase != "validating":
            source.phase = self._phase
            self._callback: _Callback | None = source
        else:
            self._callback = None

    def __exit__(self, *exc: object) -> None:
        # Only required validation can start further work under a sibling stop.
        if self._callback is not None and self._callback.phase == "validating":
            self._callback.phase = "reporting"


async def _invoke_agent_tool(work: Callable[[], Awaitable[_T]]) -> _T:
    """Attach the invocation to the callback selected by the batch or deadline."""
    child = _Owner("agent_tool")
    try:
        return await child.run(_stop_source(), work)
    finally:
        if child.delegation is not None and (resume := _active_resume()) is not None:
            if (plan := resume.plan) is not None:
                plan.delegations.append(child.delegation)


async def _await_timed_tool(tool: asyncio.Future[Any], timeout: float) -> Any:
    # A deadline stops the tool. A parent stop also interrupts this waiter.
    try:
        await wait_for_owned_tasks((tool,), timeout=timeout)
        if tool.done():
            return _task_result(tool)
        _stop_task(tool, allow_result=True)
        await wait_for_owned_tasks((tool,))
    except asyncio.CancelledError:
        _stop_task(tool, allow_result=_stop_allows_result())
        # A sibling stop also cancels the wrapper. Let the batch report an earlier child failure.
        if not tool.done():
            await wait_for_owned_tasks((tool,))
        if not tool.cancelled():
            if _stop_allows_result():
                return tool.result()
            tool.result()
        raise
    if tool.cancelled():
        raise asyncio.TimeoutError
    return tool.result()


_InvocationKey: TypeAlias = tuple[str, str]
_RequiredOutput: TypeAlias = tuple[set[_InvocationKey], _InvocationKey]


class _ToolProducer(AbstractContextManager[None]):
    """Report one invocation's outcome, even when it finishes in a different task."""

    def __init__(
        self,
        parent: _ToolProducer | None,
        outputs: set[_InvocationKey] | None,
        key: _InvocationKey | None,
    ) -> None:
        # A caller needs its own output if a nested tool did work before the caller failed.
        self._calls: tuple[_RequiredOutput, ...] = parent._calls if parent is not None else ()
        if outputs is not None and key is not None:
            self._calls = (*self._calls, (outputs, key))
        self._producing: _Callback | _Owner | None = None

    def __enter__(self) -> None:
        # A split invocation takes over from the task that ran its input checks.
        self._producing = _stop_source()

    def require_output(self) -> None:
        """An observed return or interruption survives later errors in the same call."""
        for outputs, key in self._calls:
            outputs.add(key)

    def record_interrupt(self, recipient: _Owner | _Callback | None) -> None:
        producer = self._producing
        if producer is not None and producer.cancelled:
            # Interrupting a deadline waiter doesn't establish that its producer stopped.
            while recipient is not None and recipient is not producer:
                recipient = recipient.parent
            if recipient is producer:
                self.require_output()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        # A waiter can be cancelled even when the producer reported an ordinary error.
        if self._producing is not _stop_source():
            return
        self._producing = None
        if exc_type is None or isinstance(exc, asyncio.CancelledError):
            self.require_output()


def _record_tool_interrupt(recipient: _Callback | _Owner) -> None:
    if recipient.invocation is not None:
        recipient.invocation.record_interrupt(recipient)


class _ToolDispatch(AbstractContextManager[None]):
    def __init__(self, caller: _Callback | _Owner, producer: _ToolProducer) -> None:
        self._caller = caller
        self._previous = caller.invocation
        self._producer = producer

    def __enter__(self) -> None:
        self._caller.invocation = self._producer
        self._producer.__enter__()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._caller.invocation = self._previous
        self._producer.__exit__(exc_type, exc, tb)


_unobserved = nullcontext()


def _tool_dispatch(
    context: RunContextWrapper, key: _InvocationKey | None
) -> AbstractContextManager[None]:
    if (caller := _stop_source()) is None:
        return _unobserved
    outputs = None
    if (
        key is not None
        and (resume := _active_resume()) is not None
        and resume.state._context is context
    ):
        outputs = resume.required_outputs
    if outputs is None and caller.invocation is None:
        return _unobserved
    return _ToolDispatch(caller, _ToolProducer(caller.invocation, outputs, key))


def _tool_producer() -> AbstractContextManager[None]:
    source = _stop_source()
    return (
        source.invocation if source is not None and source.invocation is not None else _unobserved
    )


def _require_tool_output() -> None:
    """Keep evidence of a return or cancellation across conversion and error handling."""
    if (source := _stop_source()) is not None and source.invocation is not None:
        source.invocation.require_output()
