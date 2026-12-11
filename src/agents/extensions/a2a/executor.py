"""Expose an Agent through the official A2A request handler."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from a2a.helpers.proto_helpers import (
    get_data_parts,
    new_data_part,
    new_task_from_user_message,
    new_text_part,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Message, Part, Role, Task, TaskState
from a2a.utils.errors import InvalidParamsError, UnsupportedOperationError
from pydantic import BaseModel

from ...agent import Agent
from ...exceptions import _is_tool_local_cancellation
from ...items import TResponseInputItem
from ...lifecycle import RunHooks
from ...memory.session import Session
from ...run import DEFAULT_MAX_TURNS, RunConfig, Runner
from ...run_context import RunContextWrapper
from ...run_state import RunState


class A2AApprovalHandler(Protocol):
    """Application authority for paused runs. Store state privately, never in a public Task."""

    async def save(self, request: RequestContext, state: RunState[Any, Any]) -> None:
        """Bind the paused run to its authenticated owner, task and context before returning."""
        ...

    async def resume(self, request: RequestContext) -> RunState[Any, Any] | None:
        """Atomically claim and return the authorized state with decisions applied, or None to wait.

        Validate ownership, task liveness and the current approval generation in trusted storage.
        Never use an incoming message as a checkpoint or as proof of authorization.
        """
        ...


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


def _output(value: Any) -> list[Part]:
    if isinstance(value, str):
        return [new_text_part(value, media_type="text/plain")]
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    # Check that the JSON value can round-trip through protobuf's double representation.
    json_value = json.loads(json.dumps(value, allow_nan=False))
    part = new_data_part(json_value, media_type="application/json")
    if get_data_parts([part])[0] != json_value:
        raise ValueError("Output cannot be represented losslessly as an A2A data part")
    return [part]


class _Progress(RunHooks[Any]):
    """Emit progress without publishing model deltas, tool arguments or intermediate outputs."""

    def __init__(self, updater: TaskUpdater) -> None:
        self.updater = updater

    async def on_llm_start(
        self,
        context: RunContextWrapper[Any],
        agent: Agent[Any],
        system_prompt: str | None,
        input_items: list[TResponseInputItem],
    ) -> None:
        await self.updater.start_work(self.updater.new_agent_message([new_text_part("Processing")]))


class A2AExecutor(AgentExecutor):
    """Run a local Agent as an A2A task with the official DefaultRequestHandler.

    The application owns the card, authentication, authorization, session lifetime and any
    checkpoint storage. The handler owns task scheduling, persistence and cancellation.
    Factories run per request. A resumed RunState supplies its own application context.
    """

    def __init__(
        self,
        agent: Agent[Any],
        *,
        run_config: RunConfig | dict[str, Any] | None = None,
        max_turns: int | None = DEFAULT_MAX_TURNS,
        context_factory: Callable[[RequestContext], Awaitable[Any]] | None = None,
        session_factory: Callable[[RequestContext], Awaitable[Session]] | None = None,
        input_mapper: Callable[[Message], str] = _input,
        output_mapper: Callable[[Any], list[Part]] = _output,
        approvals: A2AApprovalHandler | None = None,
    ) -> None:
        self._agent = agent
        self._run_config = run_config
        self._max_turns = max_turns
        self._context_factory = context_factory
        self._session_factory = session_factory
        self._input_mapper = input_mapper
        self._output_mapper = output_mapper
        self._approvals = approvals

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Start a new task or wake a paused run after a trusted application decision."""
        message = context.message
        if (
            message is None
            or message.role != Role.ROLE_USER
            or not message.parts
            or not message.message_id
        ):
            raise InvalidParamsError(message="Expected a user message with an ID and parts")
        current = context.current_task
        updater = TaskUpdater(event_queue, message.task_id, message.context_id)
        run_input: str | RunState[Any, Any]
        if current is None:
            task, run_input = self._prepare_input(message)
            await event_queue.enqueue_event(task)
        elif current.status.state != TaskState.TASK_STATE_INPUT_REQUIRED or self._approvals is None:
            raise UnsupportedOperationError(message="This task is not waiting for approval")

        try:
            session = (
                await self._session_factory(context) if self._session_factory is not None else None
            )
            app_context = None
            if current is None:
                if self._context_factory is not None:
                    app_context = await self._context_factory(context)
            else:
                assert self._approvals is not None
                state = await self._approvals.resume(context)
                if state is None:
                    await self._waiting(updater)
                    return
                # An approved tool can run and finish before another model call.
                await updater.start_work()
                run_input = state

            result = await Runner.run(
                self._agent,
                run_input,
                context=app_context,
                session=session,
                hooks=_Progress(updater),
                run_config=self._run_config,
                max_turns=self._max_turns,
            )
            if result.interruptions:
                if self._approvals is None:
                    await updater.failed()
                    return
                await self._approvals.save(context, result.to_state())
                await self._waiting(updater)
                return
            parts = self._output_mapper(result.final_output)
            if not parts:
                raise ValueError("An output mapper must produce at least one part")
        except (Exception, asyncio.CancelledError) as error:
            # Only the handler owns cancellation of the entire task.
            if isinstance(error, asyncio.CancelledError) and not _is_tool_local_cancellation(error):
                raise
            # Task status is public. Keep tool, model and checkpoint failures private.
            await updater.failed()
            return
        await updater.add_artifact(parts=parts, last_chunk=True)
        await updater.complete()

    def _prepare_input(self, message: Message) -> tuple[Task, str]:
        try:
            task = new_task_from_user_message(message)
            text = self._input_mapper(message)
            if text.strip():
                return task, text
        except Exception:
            # Keep application mapper errors out of the public protocol response.
            pass
        raise InvalidParamsError(message="Unsupported or empty input")

    async def _waiting(self, updater: TaskUpdater) -> None:
        await updater.requires_input(
            updater.new_agent_message([new_text_part("Awaiting application approval")])
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """The default handler cancels the producer awaiting Runner.run and settles the task.

        This executor creates no detached jobs. The application must invalidate private
        checkpoints when its task store records a terminal state, including cancellation.
        """
