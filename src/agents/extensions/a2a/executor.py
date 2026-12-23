"""Expose an Agent through the official A2A request handler."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, Protocol, TypeAlias, TypeVar, cast
from weakref import WeakValueDictionary

from a2a.helpers import (
    get_data_parts,
    new_data_artifact,
    new_task_from_user_message,
    new_text_artifact,
    new_text_message,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Artifact, Message, Role, Task, TaskState
from a2a.utils.errors import InternalError, InvalidParamsError, UnsupportedOperationError
from pydantic import ConfigDict, TypeAdapter
from typing_extensions import TypedDict

from ...agent import Agent
from ...exceptions import AgentsException
from ...items import TResponseInputItem
from ...lifecycle import RunHooks
from ...memory import Session
from ...result import RunResult
from ...run import DEFAULT_MAX_TURNS, RunConfig, Runner
from ...run_config import _coerce_run_config
from ...run_internal.run_cancellation import _run_with_cancellation
from ...run_internal.turn_preparation import validate_run_hooks
from ...run_state import RunState
from ...util._types import MaybeAwaitable
from ._publication import A2APublisher, Publication


class A2ARetryableResumeError(AgentsException):
    """Signal a temporary failure before an approval was consumed.

    Raise only from prepare, a publisher factory or claim when the same checkpoint
    is still safe to claim. An initial request has no checkpoint and fails.
    """


class A2AApprovalHandler(Protocol):
    """Application authority for paused runs. Store state privately, never in a public Task."""

    async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
        """Bind the paused run to its authenticated owner, task and context before returning.

        Raise if the checkpoint cannot be saved. The task fails without advertising
        a new pause, even if an earlier decision has already been consumed.
        """
        pass

    async def claim(self, request: RequestContext) -> RunState[Any, Any] | None:
        """Atomically claim and return the authorized state with decisions applied, or None to wait.

        Validate ownership, task liveness and the current approval generation in trusted storage.
        Never use an incoming message as a checkpoint or as proof of authorization.
        Restore the private checkpoint into a RunState before returning it.
        Return None only for a pending decision. Raise A2ARetryableResumeError only
        if no claim took effect. Never retry an uncertain commit automatically.
        """
        pass


def _input(message: Message) -> str:
    values: list[str] = []
    for part in message.parts:
        if part.HasField("text"):
            values.append(part.text)
        elif part.HasField("data"):
            values.append(
                json.dumps(get_data_parts([part])[0], ensure_ascii=False, allow_nan=False)
            )
        else:
            raise ValueError("Expected text or JSON")
    return "\n".join(values)


_OUTPUT = TypeAdapter(Any, config=ConfigDict(ser_json_inf_nan="constants"))


_Input: TypeAlias = str | list[TResponseInputItem]
_State: TypeAlias = RunState[Any, Any]
_OutputMapper: TypeAlias = Callable[[RunResult, RequestContext], MaybeAwaitable[list[Artifact]]]
_T = TypeVar("_T")

_T_co = TypeVar("_T_co", covariant=True)


@dataclass(frozen=True)
class _WithPublisher(Generic[_T_co]):
    factory: Callable[[A2APublisher], _T_co]

    def bind(self, publish: A2APublisher) -> _T_co:
        value = self.factory(publish)
        if inspect.isawaitable(value):
            if (
                inspect.iscoroutine(value)
                and inspect.getcoroutinestate(value) == inspect.CORO_CREATED
            ):
                value.close()
            raise TypeError(
                "Publisher factories must return a ready value. Await setup in prepare()."
            )
        return value


def with_publisher(factory: Callable[[A2APublisher], _T]) -> _WithPublisher[_T]:
    """Bind a context or hooks factory to the publisher for the current run.

    Args:
        factory: Synchronous callable that receives an `A2APublisher` and returns a ready context
            or hooks object. Await asynchronous dependencies in `prepare` first.

    Returns:
        A binding for the `context` or `hooks` field in `A2ARunOptions`. The executor resolves it
        before claiming a decision. Only publish during the run, from an agent, hook, or tool.
    """
    return _WithPublisher(factory)


class A2ARunOptions(TypedDict, Generic[_T], total=False):
    """Optional Runner arguments for a single execution attempt.

    Attributes:
        context: Application context or a `with_publisher` factory that creates it.
        session: A Session object providing conversation history for this caller.
        hooks: Run-level hooks or a `with_publisher` factory that creates them.
    """

    context: _T | _WithPublisher[_T] | None
    session: Session | None
    hooks: RunHooks[_T] | _WithPublisher[RunHooks[_T]] | None


_InputMapper: TypeAlias = Callable[[Message], MaybeAwaitable[_Input]]


async def _resolve(value: MaybeAwaitable[_T]) -> _T:
    if inspect.isawaitable(value):
        return await cast(Awaitable[_T], value)
    return value


def _default_output_modes(request: RequestContext) -> set[str]:
    supported = {"text/plain", "application/json"}
    requested = request.configuration.accepted_output_modes if request.configuration else ()
    if not requested:
        return supported
    return supported.intersection(mode.partition(";")[0].strip().lower() for mode in requested)


def _output(result: RunResult, request: RequestContext) -> list[Artifact]:
    modes = _default_output_modes(request)
    value = result.final_output
    if isinstance(value, str) and "text/plain" in modes:
        return [new_text_artifact("Result", value, media_type="text/plain")]
    encoded = json.dumps(
        _OUTPUT.dump_python(value, mode="json"), ensure_ascii=False, allow_nan=False
    )
    if "application/json" in modes:
        # Protobuf numbers are doubles. Never silently round a large identifier.
        json_value = json.loads(encoded)
        artifact = new_data_artifact("Result", json_value, media_type="application/json")
        if get_data_parts(artifact.parts)[0] != json_value:
            raise ValueError("Output cannot be represented losslessly as an A2A data part")
        return [artifact]
    if "text/plain" in modes:
        return [new_text_artifact("Result", encoded, media_type="text/plain")]
    raise ValueError("No supported output mode")


class A2AExecutor(AgentExecutor):
    """Run a fixed agent behind an A2A request handler using `Runner.run()`.

    Use one executor per task ID namespace. Route active cancellations to the same worker and event
    loop. Clients can see cancellation before cleanup finishes. A terminal status cannot undo prior
    tool effects. The application owns authorization, prepared resources, and durable checkpoints.
    Process one follow-up at a time per task. Check task liveness when claiming a decision.
    This executor can resume approval interruptions. A model checkpoint fails the task.

    The input mapper, preparation callback, and output mapper can be synchronous or asynchronous.
    Use `with_publisher` for explicit A2A updates. Runner event streaming is unsupported.

    Args:
        agent: Agent used for new tasks and approval resumptions.
        run_config: Fixed Runner configuration or configuration dictionary for this executor.
        max_turns: Runner turn limit. Defaults to the SDK limit of 10. Pass `None` for no limit.
        prepare: Called as `prepare(request)` with a `RequestContext`. Return `A2ARunOptions`
            before a run or approval check. The executor never enters or closes the supplied
            resources.
        input_mapper: Called as `input_mapper(message)` with a new user `Message` before
            preparation. Return nonblank text or a nonempty `list[TResponseInputItem]`. The default
            joins text and JSON data with newlines.
            Raise `ValueError` for unsupported input. Skipped on resume.
        output_mapper: Called as `output_mapper(result, request)` with a successful `RunResult`
            and the `RequestContext`. Return a `list[Artifact]` of complete artifacts with
            distinct IDs and at least one part each. An empty list requires a
            previously published artifact. The default supports `text/plain` and
            `application/json`. Custom mappers own output mode validation.
        approvals: Application handler for saving and claiming private checkpoints. An interruption
            without a handler fails the task.
    """

    def __init__(
        self,
        agent: Agent[_T],
        *,
        run_config: RunConfig | dict[str, Any] | None = None,
        max_turns: int | None = DEFAULT_MAX_TURNS,
        prepare: Callable[[RequestContext], MaybeAwaitable[A2ARunOptions[_T]]] | None = None,
        input_mapper: _InputMapper | None = None,
        output_mapper: _OutputMapper | None = None,
        approvals: A2AApprovalHandler | None = None,
    ):
        if isinstance(run_config, dict):
            run_config = run_config.copy()
        if run_config is not None:
            # Check fixed settings before any approval. Keep the original form so
            # Runner still owns a provider that it creates for a configuration dict.
            _coerce_run_config(run_config)
        self._agent = agent
        self._run_config = run_config
        self._max_turns = max_turns
        self._prepare = prepare
        self._input_mapper = input_mapper if input_mapper is not None else _input
        self._output_mapper = output_mapper if output_mapper is not None else _output
        self._approvals = approvals
        self._active: dict[str, Publication] = {}
        # Execution plugins can wrap the queue and delay dispatch. Key early stops by
        # task ID, but retain them only while the handler owns the original queue.
        self._canceled_before_dispatch: WeakValueDictionary[str, EventQueue] = WeakValueDictionary()

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Start a new task or check a paused task for an authorized decision.

        The A2A handler invokes this method. It publishes task updates through the queue. An
        interruption saves a private checkpoint before requesting input.

        Args:
            context: Request with the user message and any current task.
            event_queue: Handler-owned queue for task status and artifact events.
        """
        if context.task_id in self._canceled_before_dispatch:
            # A before_execution plugin may have caught the producer's cancellation.
            raise asyncio.CancelledError
        message = context.message
        current = context.current_task
        if message is None:
            raise InvalidParamsError(message="Expected a user message with an ID and parts")

        # The handler can persist its staged message even when dispatch raises.
        # Replace invalid content before rejecting any unsupported continuation.
        invalid = message.role != Role.ROLE_USER or not message.parts or not message.message_id
        if invalid:
            message.CopyFrom(
                new_text_message(
                    "[Invalid message omitted]",
                    role=Role.ROLE_USER,
                    task_id=message.task_id,
                    context_id=message.context_id,
                )
            )
            if current is None:
                raise InvalidParamsError(message="Expected a user message with an ID and parts")

        if current is not None and (
            current.status.state != TaskState.TASK_STATE_INPUT_REQUIRED or self._approvals is None
        ):
            raise UnsupportedOperationError(message="This task is not waiting for approval")
        if message.task_id in self._active:
            raise UnsupportedOperationError(message="This task is already running")

        updater = TaskUpdater(event_queue, message.task_id, message.context_id)
        publication = Publication(updater, current)

        self._active[updater.task_id] = publication
        try:
            run_input: _Input | None = None
            if invalid:
                await publication.invalid_request(
                    "Send a user message with an ID and parts.", paused=True
                )
                return
            if current is None:
                task, run_input = await self._map_input(message)
                await event_queue.enqueue_event(task)
            try:
                if self._output_mapper is _output and not _default_output_modes(context):
                    await publication.invalid_request(
                        "Request text/plain or application/json.", paused=current is not None
                    )
                    return
                await self._run_prepared(context, publication, run_input)
            except asyncio.CancelledError:
                # An awaited operation can be canceled independently of CancelTask.
                # An already canceled publication will ignore this failure.
                await publication.fail()
                raise
            except Exception:
                await publication.fail()
        finally:
            self._active.pop(updater.task_id, None)

    async def _run_prepared(
        self,
        context: RequestContext,
        publication: Publication,
        run_input: _Input | _State | None,
    ) -> None:
        running = False

        def publish(update: str | Artifact) -> Awaitable[None]:
            # Check synchronously so even creating an update in a factory is invalid.
            if not running:
                raise RuntimeError("This A2A publisher is inactive or closed")
            return publication.publish(update)

        try:
            options: A2ARunOptions[Any] = {}
            if self._prepare is not None:
                options = await _resolve(self._prepare(context))
                publication.check_active()
                if (
                    not isinstance(options, dict)
                    or options.keys() - A2ARunOptions.__annotations__.keys()
                ):
                    raise TypeError("Expected only context, hooks and session in A2ARunOptions")
            app_context = options.get("context")
            hooks = options.get("hooks")
            session = options.get("session")
            if session is not None and not isinstance(session, Session):
                raise TypeError("Expected a Session in A2ARunOptions")
            if isinstance(app_context, _WithPublisher):
                app_context = app_context.bind(publish)
            if isinstance(hooks, _WithPublisher):
                hooks = hooks.bind(publish)
            # Use Runner's own check before consuming a one-time approval.
            if hooks is not None:
                validate_run_hooks(hooks)
            publication.check_active()
            if context.current_task is not None:
                assert self._approvals is not None
                run_input = await self._approvals.claim(context)
                publication.check_active()
                # Runner treats a serialized checkpoint string as fresh model input.
                if run_input is not None and not isinstance(run_input, RunState):
                    raise TypeError("claim() must return a RunState or None")
        except A2ARetryableResumeError:
            if context.current_task is None:
                raise
            await publication.invalid_request(
                "This task could not be resumed. Try again later.", paused=True
            )
            return

        if run_input is None:
            await publication.finish(None)
            return
        await publication.updater.start_work()
        publication.check_active()

        async def invoke() -> RunResult:
            nonlocal running
            publication.check_active()
            running = True
            try:
                return await Runner.run(
                    self._agent,
                    run_input,
                    context=app_context,
                    session=session,
                    hooks=hooks,
                    max_turns=self._max_turns,
                    run_config=self._run_config,
                )
            finally:
                running = False

        # Keep the task cancelable while Runner drains its children. Report any
        # unhandled failure in execute() after the scope exits.
        result = await _run_with_cancellation(invoke)
        await publication.close()
        if result.checkpoint_reason is not None:
            await publication.invalid_request(
                "This executor cannot resume a model checkpoint.", paused=False
            )
        elif result.interruptions:
            if self._approvals is None:
                raise ValueError("An interrupted run requires an approval handler")
            await self._approvals.save(context, result.to_state())
            await publication.finish(None)
        else:
            artifacts = await _resolve(self._output_mapper(result, context))
            await publication.finish(publication.final_events(artifacts))

    async def _map_input(self, message: Message) -> tuple[Task, _Input]:
        internal_error = False
        try:
            task = new_task_from_user_message(message)
            value: _Input = await _resolve(self._input_mapper(message))
            if (isinstance(value, str) and value.strip()) or (isinstance(value, list) and value):
                return task, value
        except (Exception, asyncio.CancelledError) as error:
            internal_error = not isinstance(error, ValueError)
        # Keep the mapper exception out of the public error's context.
        if internal_error:
            raise InternalError(message="Input mapping failed")
        raise InvalidParamsError(message="Unsupported or empty input")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Handle the request handler's cancellation callback.

        Args:
            context: Cancellation request identifying the task.
            event_queue: Queue associated with the active producer. The handler coordinates task
                storage and cancellation of the producer.
        """
        if context.task_id is None:
            return
        active = self._active.get(context.task_id)
        if active is None:
            # The handler settles cancellation directly in the store. Sending an event
            # before dispatch would persist a staged but unvalidated follow-up.
            self._canceled_before_dispatch[context.task_id] = event_queue
            return
        await active.cancel(event_queue)
