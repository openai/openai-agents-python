"""Run durable jobs using the SDK's normal guardrail, tool and approval paths."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any, cast

from agents import (
    Agent,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    RunResult,
    RunResultStreaming,
    RunState,
    ToolApprovalItem,
    ToolOriginType,
    TResponseInputItem,
    UserError,
)
from agents._tool_identity import (
    get_function_tool_lookup_key_for_tool,
    get_tool_call_qualified_name,
)
from agents.decorators import tool
from agents.run_config import ToolExecutionConfig
from agents.run_internal.model_retry import _FailureHandler, _ModelFailureObserver
from agents.run_internal.tool_execution import _CheckpointBeforeTools
from agents.tool_context import ToolContext
from agents.util._json import json_dumps

from . import background
from ._background_jobs import (
    ApprovalRequest,
    BackgroundContext,
    Claim,
    Decision,
    InputRequest,
    Job,
    LostClaim,
    Queue,
    RemoteTaskRef,
    new_id,
)

if TYPE_CHECKING:
    from .durable_background import BackgroundChat


async def start_remote_task(
    ctx: ToolContext[BackgroundContext],
    submit: Callable[[str], Awaitable[RemoteTaskRef]],
    *,
    reconcile: Callable[[str], Awaitable[RemoteTaskRef]] | None = None,
) -> RemoteTaskRef:
    """Submit one remote task per specialist tool call, or recover its saved reference.

    Use this inside a function tool with failure_error_function=None. Submit
    receives a stable operation ID. Use it as the destination's idempotency
    key when supported. After a crash with no saved response, reconcile must
    look up that same operation at the destination. Without a reconciler the
    task fails and its unconfirmed IDs are available through chat.get().
    A failed task with unconfirmed IDs is terminal. Reconcile it at the
    destination before starting new work. Only use submit as reconcile
    when the receiver enforces idempotency for that key.
    Do not assume a transport's message ID prevents duplicate submissions.
    """
    record = ctx.context._record_remote
    if record is None or ctx.context.task_id is None or not ctx.tool_call_id:
        raise UserError("Start remote work inside a durable specialist's function tool.")
    operation = sha256(f"{ctx.context.run_id}/{ctx.tool_call_id}".encode()).hexdigest()
    fresh, saved = await record(operation, None)
    if saved is not None:
        return saved
    if fresh:
        try:
            ref = await submit(operation)
        except Exception:
            if reconcile is None:
                raise
            # The submission may have outlived the lease or the caller's access.
            _, saved = await record(operation, None)
            if saved is not None:
                return saved
            ref = await reconcile(operation)
    elif reconcile is not None:
        ref = await reconcile(operation)
    else:
        raise UserError("Reconcile this unconfirmed remote request before resubmitting.")
    if not isinstance(ref, RemoteTaskRef):
        raise UserError("Return the remote task reference.")
    await record(operation, ref)
    return ref


@tool(needs_approval=True, failure_error_function=None)
async def request_user_input(ctx: ToolContext[BackgroundContext], question: str) -> str:
    """Ask the user for missing information and pause until they answer. Never request approval."""
    return ctx.context._answers[ctx.tool_call_id]


def _pending(item: ToolApprovalItem, request_id: str) -> Decision:
    name = get_tool_call_qualified_name(item.raw_item)
    if not name or not item.call_id or item.arguments is None:
        raise UserError("A durable approval requires a named function call with arguments.")
    request: ApprovalRequest | InputRequest
    # An enabled MCP tool can share a name with a disabled local registration.
    # For local functions, tool_namespace preserves the original wrapped callable.
    if (
        item.tool_origin is not None
        and item.tool_origin.type == ToolOriginType.FUNCTION
        and item.tool_lookup_key is not None
        and any(
            get_function_tool_lookup_key_for_tool(t) == item.tool_lookup_key
            and getattr(t, "__wrapped__", None) is request_user_input.__wrapped__
            for t in item.agent.tools
        )
    ):
        question = json.loads(item.arguments)["question"]
        if not isinstance(question, str) or not question.strip():
            raise UserError("Ask a nonempty question.")
        request = InputRequest(request_id, question)
    else:
        request = ApprovalRequest(request_id, name, item.arguments)
    return Decision(request=request, call_id=item.call_id)


def _snapshot(state: RunState[Any]) -> str:
    # Restore with the authenticated worker context. Never restore credentials from storage.
    return state.to_string(context_serializer=lambda _: {}, strict_context=True)


class _Access(background._BackgroundHooks[BackgroundContext], _ModelFailureObserver):
    """Apply the same access checks to all turns, including automatic replies."""

    def __init__(self, chat: BackgroundChat, claim: Claim, observe: _FailureHandler) -> None:
        self.chat = chat
        self.claim = claim
        self.observe = observe
        self.model_attempt = claim.job.attempts

    async def check(self) -> None:
        await self.chat._admit(self.claim)


class _Steps(_Access, _CheckpointBeforeTools[BackgroundContext]):
    def __init__(self, chat: BackgroundChat, claim: Claim, observe: _FailureHandler) -> None:
        super().__init__(chat, claim, observe)
        self.state: RunState[Any] | None = None
        self._fragments: list[str] = []
        self._flush_at = 0.0

    async def record_remote(
        self, operation: str, ref: RemoteTaskRef | None
    ) -> tuple[bool, RemoteTaskRef | None]:
        if ref is not None:
            # A returned reference acknowledges an existing submission. Losing access
            # after the peer accepted it must not turn it into an unknown outcome.
            def acknowledge(q: Queue, job: Job) -> None:
                if operation not in job.remote or job.remote[operation] not in (None, ref):
                    raise UserError("Remote task reference changed for the same invocation.")
                job.remote[operation] = ref

            await self.chat._service._settle(self.claim, acknowledge)
            # Returning to the tool may start more work, such as polling the peer.
            await self.check()
            return False, ref

        def reserve(q: Queue) -> tuple[bool, RemoteTaskRef | None]:
            receipts = q.owned(self.claim).remote
            fresh = operation not in receipts
            return fresh, receipts.setdefault(operation, None)

        def discard(q: Queue, job: Job) -> None:
            if job.remote.get(operation) is None:
                job.remote.pop(operation, None)

        fresh, saved = await self.chat._change(reserve)
        try:
            await self.chat._confirm_dispatch(self.claim)
        except (Exception, asyncio.CancelledError):
            # Only this fresh intent is known to precede submit(). A lost
            # receipt from an earlier attempt still requires reconciliation.
            if fresh:
                with suppress(LostClaim):
                    await self.chat._service._settle(self.claim, discard)
            raise
        return fresh, saved

    async def checkpoint_outputs(self) -> None:
        if self.state is not None:
            await self.save(self.state)

    async def save(self, state: RunState[Any], *, waiting: bool = False) -> None:
        checkpoint = _snapshot(state)

        def commit(q: Queue) -> None:
            job = q.owned(self.claim)
            if None in job.remote.values():
                raise UserError("Remote task submission has an unknown outcome.")
            job.checkpoint = checkpoint
            job.attempts = 1
            job.decisions.clear()
            if waiting:
                job.decisions = [_pending(item, new_id()) for item in state.get_interruptions()]
                job.status = "waiting"
                job.token = None
                job.until = 0
                job.attempts = 0
                q.emit(job)

        await self.chat._change(commit)
        self.model_attempt = 1
        self.claim.job.checkpoint = checkpoint
        self.claim.job.decisions.clear()

    async def delta(self, text: str) -> None:
        # Publish the first fragment immediately, then batch bursts of small tokens.
        self._fragments.append(text)
        if asyncio.get_running_loop().time() >= self._flush_at:
            await self.flush()

    async def flush(self) -> None:
        if self._fragments:
            text = "".join(self._fragments)
            await self.chat._change(lambda q: q.emit(q.owned(self.claim), "text_delta", text))
            self._fragments.clear()
            self._flush_at = asyncio.get_running_loop().time() + 0.05

    async def run(
        self,
        agent: Agent[BackgroundContext],
        context: BackgroundContext,
        config: RunConfig,
    ) -> RunResult | RunResultStreaming | None:
        job = self.claim.job
        preview = job.agent is None and not (
            agent.input_guardrails
            or agent.output_guardrails
            or config.input_guardrails
            or config.output_guardrails
        )
        while True:
            await self.check()
            self.paused = False
            request: RunState[Any] | list[TResponseInputItem]
            if job.checkpoint is None:
                request = [*self.claim.history, {"role": "user", "content": job.input}]
            else:
                request = await RunState.from_string(
                    agent,
                    job.checkpoint,
                    context_override=RunContextWrapper(context),
                    strict_context=True,
                )
                if job.decisions:
                    for item, decision in zip(
                        request.get_interruptions(), job.decisions, strict=True
                    ):
                        if (
                            decision.approved is None
                            or item.call_id != decision.call_id
                            or _pending(item, decision.request.id).request != decision.request
                        ):
                            raise UserError("The saved approval no longer matches this call.")
                        if decision.approved:
                            request.approve(item)
                        else:
                            request.reject(item)
                    await self.save(request)
            self.state = request if isinstance(request, RunState) else None
            result: RunResult | RunResultStreaming
            async with background._own_run_tasks(self.claim.stopping) as owned:
                if job.agent is None:
                    result = Runner.run_streamed(
                        agent, request, context=context, run_config=config, hooks=self
                    )
                    await background._drain_reply(
                        result, owned, self.delta if preview else None, self.claim.stopping.set
                    )
                    await self.flush()
                else:
                    result = await Runner.run(
                        agent, request, context=context, run_config=config, hooks=self
                    )
            if result.final_output is not None:
                return result
            waiting = bool(result.interruptions)
            if waiting and job.agent is None:
                raise UserError("Only a specialist may request approval.")
            if not self.paused and not waiting:
                raise UserError("The agent stopped without a result or pending calls.")
            await self.save(result.to_state(), waiting=waiting)
            if waiting:
                return None


@background._preserve_redaction
async def run_job(
    chat: BackgroundChat,
    claim: Claim,
    agent: Agent[BackgroundContext],
    config: RunConfig,
    observe: _FailureHandler,
) -> None:
    steps = _Steps(chat, claim, observe)
    context = BackgroundContext(
        claim.key.account_id,
        claim.key.session_id,
        claim.job.run_id,
        claim.job.task_id,
        claim.job.answers,
        steps.record_remote if claim.job.agent is not None else None,
    )
    config = replace(
        config,
        # The worker must check the lease and access again on each attempt.
        # An explicit zero disables both Runner and built-in provider retries.
        model_settings=ModelSettings()
        .resolve(config.model_settings)
        .resolve({"retry": {"max_retries": 0}}),
        tool_execution=replace(
            config.tool_execution or ToolExecutionConfig(), max_function_tool_concurrency=1
        ),
        tool_name_collision_policy="error",
    )
    result: RunResult | RunResultStreaming
    if claim.job.agent is None and claim.job.task_id is not None:
        # Only a single bound result reader is present. A retry can repeat
        # generation, but it cannot repeat a specialist action.
        task_id = claim.job.task_id

        def report(q: Queue) -> str:
            q.owned(claim)
            task = q.task(task_id)
            data = {"task_id": task_id, "agent": task.agent, "status": task.status}
            if task.status == "completed":
                data["output"] = task.output
            elif None in task.remote.values():
                data["remote_outcome"] = "unknown"
            return json_dumps(data)

        reader, options = background._completion_turn(agent, await chat._read(report), config)
        async with background._own_run_tasks(claim.stopping):
            result = await Runner.run(
                reader,
                cast(list[TResponseInputItem], claim.history),
                context=context,
                run_config=options,
                hooks=_Access(chat, claim, observe),
            )
    else:
        output = await steps.run(agent, context, config)
        if output is None:
            return
        result = output
    text = background._reply_text(result)
    history = result.to_input_list(mode="normalized")
    await chat._change(
        lambda q: q.finish(
            q.owned(claim), text, history, deliver=chat._service._deliver is not None
        )
    )
