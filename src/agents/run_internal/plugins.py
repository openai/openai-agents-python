"""Resolve live plugin installations for one Runner invocation."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass
from types import BuiltinMethodType, MethodType
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast
from weakref import ref

from ..exceptions import (
    PluginConflictError,
    PluginDeniedError,
    PluginError,
    _await_data_redacted_error_boundary,
    _copy_data_redacted_process_control_error,
    _detach_data_redacted_error_traceback,
)
from ..logger import logger
from ..plugins import (
    _CHECK_HOOKS,
    Plugin,
    PluginContext,
    PluginDecision,
    PluginEvent,
    RequiredChecks,
)
from ._asyncio_progress import follow_tool_progress
from .plugin_checks import (
    UNFINISHED_REVIEW,
    RunRequirements,
    declared_plugin_entries,
    is_native_submission,
)
from .plugin_scope import (
    DelegatedRun,
    PluginScope,
    current_origin,
    current_plugin_run as current_plugin_run,
    plugin_failure,
    replaced_runner_method,
    unsupported_runner,
)
from .run_cancellation import (
    _check_dispatch_source,
    _Owner,
    _preserve_run_failure,
    _stop_source,
)

if TYPE_CHECKING:
    from ..agent import Agent
    from ..plugins import ToolGrant
    from ..result import RunResultStreaming
    from ..run_config import RunConfig
    from ..run_context import RunContextWrapper, TContext
    from ..run_state import RunState
    from ..util._types import MaybeAwaitable
    from .plugin_actions import PluginAction
    from .run_cancellation import _Callback


@dataclass(frozen=True)
class InstalledPlugin:
    plugin: Plugin[Any]
    source: str
    policy_id: str | None = None

    @property
    def label(self) -> str:
        return f"{self.plugin.name} {self.plugin.version} at {self.source}"

    def enforce_decision(self, ctx: PluginContext[Any], hook: str, decision: object) -> None:
        """Raise on a veto or invalid return. Only check_tool can request review."""
        if decision is None or (decision is PluginDecision.REVIEW and hook == "check_tool"):
            return
        source = f"{self.label} ({hook}, turn {ctx.turn})"
        if decision is PluginDecision.DENY:
            error = plugin_failure(f"{source} returned PluginDecision.DENY.", PluginDeniedError)
            report_event(self, ctx, hook, "denied")
        else:
            choices = "None or PluginDecision.DENY"
            if hook == "check_tool":
                choices = "None, PluginDecision.DENY or PluginDecision.REVIEW"
            error = plugin_failure(f"{source} must return {choices}.")
            report_event(self, ctx, hook, "failed")
        raise error


def process_exit(error: BaseException) -> BaseException | None:
    # The owner delivers a cancelled run. A callback can also abandon its own
    # work (e.g. await a cancelled lookup). Report that as a plugin failure
    # before a tool's recovery code can mistake it for permission to proceed.
    if issubclass(type(error), asyncio.CancelledError):
        return None
    return _copy_data_redacted_process_control_error(error)


def resolve_plugins(
    owner: Agent[Any] | RunConfig | None,
    source: str,
    *,
    inherited: tuple[InstalledPlugin, ...] = (),
    freeze: bool = False,
    declared_only: bool = False,
) -> tuple[InstalledPlugin, ...]:
    """Read each entry once. Constructors freeze the app's list during validation."""
    if owner is None:
        return inherited
    issuer = None if freeze else current_origin()
    error: BaseException
    try:
        if declared_only:
            # A supplier can change a lazy installation at dispatch.
            entries = declared_plugin_entries(owner)
            if entries is None:
                return inherited
        else:
            entries = owner.plugins
        if freeze:
            owner.plugins = entries = tuple(entries)
        if not entries:
            return inherited
        if issuer is not None:
            issuer.record_plugin_use()
        resolved = {item.plugin.name: item for item in inherited}
        for index, entry in enumerate(entries):
            location = f"{source}[{index}]"
            if isinstance(entry, Plugin):
                item = InstalledPlugin(entry, location)
            elif isinstance(entry, RequiredChecks):
                item = InstalledPlugin(entry.plugin, location, entry.policy_id)
            else:
                error = PluginError(
                    f"{location} needs a Plugin or RequiredChecks. "
                    "If the package exports a factory, call it."
                )
                break
            if previous := resolved.get(item.plugin.name):
                error = PluginConflictError(
                    f"{previous.label} and {item.label} install the same plugin name. "
                    "Remove one of these entries."
                )
                break
            resolved[item.plugin.name] = item
        else:
            return tuple(resolved.values())
    except BaseException as exc:
        error = process_exit(exc) or PluginError(
            f"Could not read {source}. Check that it supplies your list of approved plugins."
        )
    if issuer is not None:
        issuer.record_plugin_use(error if isinstance(error, PluginError) else None)
    raise error


def _same_observer(a: Callable[[PluginEvent], None], b: Callable[[PluginEvent], None]) -> bool:
    # Separate lookups of the same bound method produce distinct Python objects.
    return a is b or (
        isinstance(a, MethodType | BuiltinMethodType) and type(b) is type(a) and a == b
    )


def _check_resume_agent(root: Agent[Any], state: RunState[Any]) -> None:
    original = state._starting_agent
    if original is None or original is root:
        return

    from .._public_agent import get_public_agent

    original = get_public_agent(original)
    root = get_public_agent(root)
    current = state._current_agent
    if original is root:
        return
    # Check for an installation without loading a package the shop just removed.
    control = None
    try:
        if not (
            original.plugins
            or root.plugins
            or (current is not None and get_public_agent(current).plugins)
        ):
            return
    except BaseException as exc:
        control = process_exit(exc)
    if control is not None:
        if issuer := current_origin():
            issuer.record_plugin_use()
        raise control
    raise plugin_failure(
        "This state belongs to a different starting Agent. To use the current "
        "plugin settings, restore it with "
        "await RunState.from_string(replacement_agent, state.to_string())."
    )


class _Subscription:
    """Deliver receipts on the installing app's loop, outside any Task."""

    def __init__(self, observer: Callable[[PluginEvent], None]) -> None:
        self.observer = observer
        self._loop = ref(asyncio.get_running_loop())
        self._reported = False

    def report(self, event: PluginEvent) -> None:
        loop = self._loop()
        if loop is None:
            return
        self._reported = True
        try:
            # call_soon_threadsafe captures the reporter's context, even from another loop.
            loop.call_soon_threadsafe(self._notify, event)
        except RuntimeError:
            if not loop.is_closed():
                raise

    def _notify(self, event: PluginEvent) -> None:
        try:
            self.observer(event)
        except BaseException as exc:
            control = process_exit(exc)
        else:
            return
        if isinstance(control, (KeyboardInterrupt, SystemExit)):
            # asyncio re-raises these from loop callbacks.
            raise control
        logger.warning("Plugin diagnostics callback failed.")

    async def drain(self, failed: bool) -> None:
        if self._reported:
            # Resume behind the callbacks already queued on this loop.
            with _preserve_run_failure(failed):
                await asyncio.sleep(0)


@dataclass(frozen=True)
class InheritedPlugins:
    """The enclosing run's selections when this run was created."""

    config: RunConfig
    app_config: RunConfig | None
    configured: bool
    depth: int
    shared: tuple[InstalledPlugin, ...]
    observers: tuple[_Subscription, ...]
    required: tuple[InstalledPlugin, ...]


class PluginRun:
    def __init__(
        self,
        config: RunConfig,
        root: Agent[Any],
        state: RunState[Any] | None,
        parent: InheritedPlugins | None,
        *,
        delegation: DelegatedRun | None = None,
    ) -> None:
        # Only an independent Runner call can establish an app.
        self.app_config: RunConfig | None = config if delegation is None else None
        self.configured: bool = config.on_plugin_event is not None
        if parent is not None:
            self.app_config = parent.app_config
            self.configured = self.configured or parent.configured
        if self.configured and (issuer := current_origin()) is not None:
            issuer.record_plugin_use()
        self.config = config
        self.turn = state._current_turn if state is not None else 0
        self.stream: RunResultStreaming | None = None
        # Concurrent runs can share the app's context and finish with different outputs.
        self.checked_output: PluginAction | None = None
        if state is not None:
            if state._review_checkpoint is None:
                raise plugin_failure(UNFINISHED_REVIEW)
            _check_resume_agent(root, state)
        self.depth: int = 0 if parent is None else parent.depth + 1
        self.shared: tuple[InstalledPlugin, ...] = parent.shared if parent is not None else ()
        self.observers: tuple[_Subscription, ...] = parent.observers if parent is not None else ()
        self.local_observer: Callable[[PluginEvent], None] | None = None
        # Agent.as_tool forwards the same config unless the supplier sets its own.
        if parent is None or config is not parent.config:
            source = "RunConfig.plugins"
            if parent is not None:
                source = f"nested run {self.depth} {source}"
            self.shared = resolve_plugins(config, source, inherited=self.shared)
            observer = config.on_plugin_event
            if observer is not None and not any(
                _same_observer(observer, previous.observer) for previous in self.observers
            ):
                self.local_observer = observer
        self._agents: dict[int, tuple[Agent[Any], tuple[InstalledPlugin, ...]]] = {}
        self.required: RunRequirements = RunRequirements(
            self.bind, self.shared, root, state, parent.required if parent is not None else ()
        )
        if delegation is not None:
            delegation.admit(configured=self.configured)

    @property
    def tool_grants(self) -> Sequence[ToolGrant]:
        return self.app_config.plugin_tool_grants if self.app_config is not None else ()

    def snapshot(self) -> InheritedPlugins:
        return InheritedPlugins(
            config=self.config,
            app_config=self.app_config,
            configured=self.configured,
            depth=self.depth,
            shared=self.shared,
            observers=self.observers,
            required=self.required.snapshot(),
        )

    def enter_agent(self, agent: Agent[Any]) -> None:
        """Carry a selected handoff destination's checks into subsequent work."""
        self.required.visit(agent, self.bind(agent))

    def bind(self, agent: Agent[Any]) -> tuple[InstalledPlugin, ...]:
        """Snapshot this agent's installation the first time the run reaches it."""
        from .._public_agent import get_public_agent

        agent = get_public_agent(agent)
        if bound := self._agents.get(id(agent)):
            return bound[1]
        entries = resolve_plugins(agent, "Agent.plugins", inherited=self.shared)
        if (self.configured or entries) and (name := replaced_runner_method()) is not None:
            raise plugin_failure(unsupported_runner(name))
        if entries:
            if self.app_config is None:
                raise PluginError(
                    "This delegate needs plugins, but Runner cannot verify who requested it. "
                    "Forward the SDK-issued context and await the delegate inside its invocation. "
                    "For a queue, start the job's task in the Python context "
                    "captured with contextvars.copy_context() at submission. "
                    "For an independent run, call Runner on the Agent directly."
                )
            self.configured = True
        # Retain the agent so a later handoff destination cannot reuse its object ID.
        self._agents[id(agent)] = (agent, entries)
        return entries


def plugin_run(
    config: RunConfig,
    starting_agent: Agent[Any],
    run_state: RunState[Any] | None,
    *,
    delegation: DelegatedRun | None,
    stream: RunResultStreaming | None = None,
) -> AbstractAsyncContextManager[PluginRun]:
    parent = (
        live.snapshot() if delegation is not None and (live := delegation.local_parent()) else None
    )
    scope = PluginScope(
        delegation.origin if delegation is not None and parent is not None else None
    )
    if stream is not None:
        stream._plugin_admission = (
            "native"
            if is_native_submission(config, starting_agent, run_state, parent)
            else "unverified"
        )
    return _activate(scope, config, starting_agent, run_state, parent, stream, delegation)


@asynccontextmanager
async def _activate(
    scope: PluginScope,
    config: RunConfig,
    starting_agent: Agent[Any],
    state: RunState[Any] | None,
    parent: InheritedPlugins | None,
    stream: RunResultStreaming | None,
    delegation: DelegatedRun | None,
) -> AsyncIterator[PluginRun]:
    local = None
    failed = True
    try:
        with scope.activate():
            if stream is not None:
                stream._plugin_admission = "unverified"
            run = scope.run = PluginRun(
                config, starting_agent, state, parent, delegation=delegation
            )
            if state is not None:
                run.required.attach(state)
            if stream is not None:
                run.stream = stream
                stream._plugin_admission = None
            if run.local_observer is not None:
                local = _Subscription(run.local_observer)
                run.observers += (local,)
            yield run
        failed = False
    finally:
        scope.close()
        if local is not None:
            await local.drain(failed)


def start_plugin_turn(turn: int) -> None:
    if run := current_plugin_run():
        run.required.begin_model_turn()
        run.turn = turn


def active_plugins(
    agent: Agent[TContext], wrapper: RunContextWrapper[TContext], *, hook: str | None = None
) -> Iterator[tuple[InstalledPlugin, PluginContext[TContext]]]:
    run = current_plugin_run()
    if run is not None and (entries := run.required.for_hook(run.bind(agent), hook)):
        ctx = PluginContext(wrapper.context, agent.name, run.turn)
        for entry in entries:
            yield entry, ctx


def check_plugin_dispatch(*, settling_tool: bool = False) -> None:
    """Honor a stop even when a publisher caught cancellation and returned a value."""
    _check_dispatch(_stop_source(), settling_tool)


def capture_dispatch_check() -> Callable[[bool], None]:
    """Recheck the native issuer's stop when a supplier forwards work to another task."""
    source = _stop_source()
    ctx = copy_context()
    # A supplier can share the checker across threads. Each enters its own Context.
    return lambda settling: ctx.copy().run(_check_dispatch, source, settling)


def _check_dispatch(source: _Owner | _Callback | None, settling_tool: bool) -> None:
    from .guardrails import (
        raise_if_input_guardrail_rejected,
        raise_if_stream_input_guardrails_failed,
    )

    _check_dispatch_source(source, settling_tool=settling_tool)
    run = current_plugin_run()
    if run is not None and run.stream is not None:
        if run.stream._cancel_mode == "immediate" and not settling_tool:
            raise asyncio.CancelledError
        raise_if_stream_input_guardrails_failed(run.stream)
    raise_if_input_guardrail_rejected()


def report_event(
    entry: InstalledPlugin,
    ctx: PluginContext[Any],
    hook: str,
    action: str,
    *,
    observers: tuple[_Subscription, ...] | None = None,
    invocation_id: str | None = None,
) -> None:
    """Queue SDK-defined metadata for each subscriber."""
    if observers is None:
        run = current_plugin_run()
        observers = run.observers if run is not None else ()
    if not observers:
        return
    event = PluginEvent(
        entry.plugin.name, entry.plugin.version, ctx.turn, hook, action, invocation_id=invocation_id
    )
    for observer in observers:
        observer.report(event)


A = TypeVar("A")
R = TypeVar("R")


def invoke_hook(
    entry: InstalledPlugin,
    ctx: PluginContext[TContext],
    hook: str,
    callback: Callable[[PluginContext[TContext], A], MaybeAwaitable[R]],
    argument: A,
    /,
    *,
    accept: Callable[[R], None] | None = None,
) -> Coroutine[Any, Any, R]:
    """Invoke a publisher's callback without exposing its exception payload."""

    async def invoke() -> R:
        value = callback(ctx, argument)
        result = await value if inspect.isawaitable(value) else value
        return cast(R, result)

    def failure() -> PluginError:
        report_event(entry, ctx, hook, "failed")
        return plugin_failure(f"{entry.label} failed in {hook} on turn {ctx.turn}.")

    def receive(value: R) -> None:
        if hook in _CHECK_HOOKS:
            entry.enforce_decision(ctx, hook, value)
        if accept is not None:
            accept(value)

    return run_plugin_operation(invoke, failure, receive)


class _PublisherOwner(_Owner, Generic[R]):
    """Deliver a publisher's decision to the caller that can still act on it."""

    def __init__(self) -> None:
        super().__init__()
        self._caller_wait: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._returned: tuple[R] | None = None
        self._error: BaseException | None = None

    @property
    def cancelled(self) -> bool:
        # Task.cancel() withdraws the wait immediately. The publisher may be
        # next in the queue, ahead of the caller's cancellation handler.
        return super().cancelled or (self._caller_wait.cancelled() and not self.can_save_after_stop)

    def _wake_caller(self, _: asyncio.Task[Any] | None = None) -> None:
        if not self._caller_wait.done():
            self._caller_wait.set_result(None)

    async def wait_for_run(self, task: asyncio.Task[Any]) -> None:
        await follow_tool_progress((task,), self._caller_wait)

    def check_result(self) -> None:
        check_plugin_dispatch()

    async def _produce(
        self, parent: _Owner | _Callback | None, operation: Callable[[], Awaitable[R]]
    ) -> None:
        try:
            self._returned = (await self.run(parent, operation),)
        except asyncio.CancelledError:
            pass  # The caller delivers its own stop or reports an abandoned decision.
        except BaseException as exc:
            _detach_data_redacted_error_traceback(exc)
            self._error = exc

        # A check may cancel its task with private text and return DENY on
        # the same line. Accept that cancellation before finishing, so a task
        # monitor can see neither its reason nor an unreleased return value.
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            self._returned = None

    async def collect(
        self, operation: Callable[[], Awaitable[R]], failure: Callable[[], PluginError]
    ) -> R:
        task = asyncio.create_task(self._produce(_stop_source(), operation))
        task.add_done_callback(self._wake_caller)
        try:
            await self.join(task)
            self.check_result()
            if self._error is not None:
                raise self._error
            if self._returned is None:
                raise failure()
            return self._returned[0]
        finally:
            self._returned = self._error = None


def run_plugin_operation(
    operation: Callable[[], Awaitable[R]],
    failure: Callable[[], PluginError],
    accept: Callable[[R], None] | None = None,
) -> Coroutine[Any, Any, R]:
    """Run a callback or prepare a copy under the same ownership and privacy rules."""

    async def call() -> R:
        check_plugin_dispatch()
        try:
            value = await operation()
        except BaseException as error:
            control = process_exit(error)
        else:
            # Commit the decision while the issuer can still act on it. A sibling's
            # failure may reach the waiting supplier before our Task completes.
            check_plugin_dispatch()
            if accept is not None:
                accept(value)
            return value
        if control is not None:
            raise control
        check_plugin_dispatch()
        raise failure()

    return _await_data_redacted_error_boundary(lambda: _PublisherOwner[R]().collect(call, failure))
