"""State transitions for one conversation. All changes run inside the store transaction."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agents import UserError

from ._background_store import Conversation, StoredConversation, WorkQueue

_T = TypeVar("_T")
Status = Literal["queued", "running", "waiting", "completed", "failed", "cancelled", "timed_out"]
EventType = Literal[
    "task", "reply_started", "text_delta", "reply", "reply_failed", "delivered", "delivery_failed"
]


@dataclass(frozen=True)
class RemoteTaskRef:
    """A remote service's task ID and optional context ID. Never include credentials."""

    task_id: str
    context_id: str | None = None

    def __post_init__(self) -> None:
        if not self.task_id.strip() or (
            self.context_id is not None and not self.context_id.strip()
        ):
            raise ValueError("Use nonempty remote task and context IDs.")


@dataclass(frozen=True)
class BackgroundContext:
    """Trusted identity for a worker run. Keep credentials in the worker's tools.

    Combine run_id with ToolContext.tool_call_id for a receiver idempotency key.
    The task ID stays stable across updates. Each update starts a new run.
    """

    account_id: str
    session_id: str
    run_id: str
    task_id: str | None
    _answers: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    _record_remote: (
        Callable[[str, RemoteTaskRef | None], Awaitable[tuple[bool, RemoteTaskRef | None]]] | None
    ) = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class InputRequest:
    """A question for the authenticated user. Display question as untrusted text."""

    id: str
    question: str = field(repr=False)


@dataclass(frozen=True)
class ApprovalRequest:
    """One pending tool call. Show the exact arguments only to an authorized reviewer."""

    id: str
    tool: str
    arguments: str = field(repr=False)


@dataclass(frozen=True)
class DurableTask:
    """A snapshot of one specialist's work, scoped to an authenticated chat."""

    id: str
    run_id: str
    agent_name: str
    status: Status
    output: str | None = field(repr=False)
    approvals: tuple[ApprovalRequest, ...] = field(repr=False)
    questions: tuple[InputRequest, ...] = field(repr=False)
    remote_tasks: tuple[RemoteTaskRef, ...] = field(repr=False)
    unconfirmed: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class BackgroundEvent:
    """A saved chat event. Resume after cursor. Use run_id as the reply ID.

    Task events carry status only. reply_started replaces any partial preview
    for the same run. text_delta is provisional. Only reply commits a message.
    Use the complete reply for speech, notifications and subsequent history.
    """

    cursor: int
    type: EventType
    run_id: str
    task_id: str | None
    status: Status | None
    text: str | None = field(repr=False)

    def speech_text(self) -> str:
        """Return a committed reply without literal SDK task IDs.

        Use the full message so an ID split across streamed fragments cannot
        escape into audio. This does not remove other sensitive content.
        """
        if self.type != "reply" or self.text is None:
            raise UserError("Only a committed reply can be spoken.")
        text = re.sub(
            r"(?i)(?:task\s+id:\s*)?[0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12}",
            "",
            self.text,
        ).strip()
        if not text:
            raise UserError("This reply contains no speakable text.")
        return text


_event = TypeAdapter(BackgroundEvent)


def new_id() -> str:
    return uuid4().hex


class Decision(BaseModel):
    request: ApprovalRequest | InputRequest
    call_id: str
    approved: bool | None = None


class Job(BaseModel):
    """A queued user turn, a specialist task, or a turn reporting that task."""

    run_id: str = Field(default_factory=new_id)
    task_id: str | None = None
    agent: str | None = None
    input: str = ""
    status: Status = "queued"
    token: str | None = None
    until: float = 0
    attempts: int = 0
    checkpoint: str | None = None
    decisions: list[Decision] = Field(default_factory=list)
    answers: dict[str, str] = Field(default_factory=dict)
    history: list[Any] = Field(default_factory=list)
    updates: list[str] = Field(default_factory=list)
    output: str | None = None
    notify: bool = True
    starts: int = 0
    delivery: BackgroundEvent | None = None
    remote: dict[str, RemoteTaskRef | None] = Field(default_factory=dict)

    def snapshot(self) -> DurableTask:
        assert self.agent is not None and self.task_id is not None
        pending = [d.request for d in self.decisions if d.approved is None]
        return DurableTask(
            self.task_id,
            self.run_id,
            self.agent,
            self.status,
            self.output,
            tuple(r for r in pending if isinstance(r, ApprovalRequest)),
            tuple(r for r in pending if isinstance(r, InputRequest)),
            tuple(ref for ref in self.remote.values() if ref is not None),
            tuple(key for key, ref in self.remote.items() if ref is None),
        )


class State(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    history: list[Any] = Field(default_factory=list)
    turns: list[Job] = Field(default_factory=list)
    deliveries: list[Job] = Field(default_factory=list)
    tasks: dict[str, Job] = Field(default_factory=dict)
    receipts: dict[str, tuple[str, str]] = Field(default_factory=dict)


@dataclass(frozen=True)
class Claim:
    key: Conversation
    job: Job = field(repr=False)
    history: list[Any] = field(repr=False)
    # Never persisted. A callback may suppress cancellation and return after its owner stopped.
    stopping: asyncio.Event = field(default_factory=asyncio.Event, compare=False, repr=False)


class LostClaim(Exception):
    """Another worker or an authenticated control request superseded this operation."""


class Queue:
    """Load once, make a synchronous change and save it with any public events."""

    def __init__(self, record: StoredConversation):
        self.record = record
        self.state = (
            State.model_validate_json(record.state) if record.state is not None else State()
        )

    def runnable(self, queue: WorkQueue) -> list[Job]:
        # Process supervisor turns and channel deliveries in order. Tasks run independently.
        jobs = [] if queue == "background" else self.state.turns[:1]
        if queue != "foreground":
            jobs.extend(self.state.deliveries[:1])
            jobs.extend(t for t in self.state.tasks.values() if t.status in ("queued", "running"))
        return jobs

    def save(self) -> None:
        def due(queue: WorkQueue) -> float | None:
            jobs = self.runnable(queue)
            for job in jobs:
                if not job.until:
                    job.until = self.record.now
            return min((job.until for job in jobs), default=None)

        self.record.foreground_due_at = due("foreground")
        self.record.background_due_at = due("background")
        self.record.state = self.state.model_dump_json()

    def emit(self, job: Job, kind: EventType = "task", text: str | None = None) -> BackgroundEvent:
        event = BackgroundEvent(
            self.record.cursor + len(self.record.events) + 1,
            kind,
            job.run_id,
            job.task_id,
            job.status if kind == "task" else None,
            text,
        )
        self.record.events.append(_event.dump_json(event, exclude={"cursor"}).decode())
        return event

    def once(self, key: str, payload: tuple[Any, ...], operation: Callable[[], str]) -> str:
        digest = sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()
        receipt = self.state.receipts.get(key)
        if receipt is not None:
            if receipt[0] != digest:
                raise UserError("This request ID was used for a different operation.")
            return receipt[1]
        result = operation()
        self.state.receipts[key] = digest, result
        return result

    def claim(self, lease: float, max_attempts: int, queue: WorkQueue) -> Claim | None:
        jobs = self.runnable(queue)
        for job in sorted(jobs, key=lambda j: j.until):
            if job.until > self.record.now:
                continue
            if job.delivery is None and job.attempts >= max_attempts:
                self.finish(job, None)
                continue
            job.token = new_id()
            job.until = self.record.now + lease
            job.status = "running"
            job.attempts += 1
            if job.agent is not None:
                self.emit(job)
            elif job.delivery is None:
                self.emit(job, "reply_started")
            return Claim(
                self.record.key,
                job,
                job.history if job.agent is not None else self.state.history,
            )
        return None

    def owned(self, claim: Claim) -> Job:
        """Require a running local attempt and a valid lease for new work or output."""
        if claim.stopping.is_set():
            raise LostClaim
        return self.leased(claim)

    def leased(self, claim: Claim) -> Job:
        """Cleanup can still record a timeout or an existing receipt under the same lease."""
        if claim.job.delivery is not None:
            job = next(iter(self.state.deliveries), None)
        elif claim.job.agent is not None:
            job = self.state.tasks.get(claim.job.task_id or "")
        else:
            job = next(iter(self.state.turns), None)
        if (
            job is None
            or job.token != claim.job.token
            or job.until <= self.record.now
            or job.run_id != claim.job.run_id
        ):
            raise LostClaim
        return job

    def task(self, task_id: str) -> Job:
        task = self.state.tasks.get(task_id)
        if task is None:
            raise UserError("Unknown task in this chat.")
        return task

    def start(
        self,
        agent: str,
        text: str,
        notify: bool,
        fork: bool,
        parent: Job | None,
        max_tasks: int,
    ) -> str:
        history = list(self.state.history) if fork else []
        if parent is not None:
            if parent.starts >= max_tasks:
                raise UserError("This turn has reached its background task limit.")
            parent.starts += 1
            if fork:
                history.append({"role": "user", "content": parent.input})
        task_id = new_id()
        task = Job(task_id=task_id, agent=agent, input=text, history=history, notify=notify)
        self.state.tasks[task_id] = task
        self.emit(task)
        return task_id

    def suppress_notice(self, task_id: str) -> None:
        # Removing the notice also fences an in-flight attempt at publication.
        if self.state.turns:
            current = self.state.turns[0]
            if current.task_id == task_id and current.attempts:
                self.emit(current, "reply_failed")
        self.state.turns = [turn for turn in self.state.turns if turn.task_id != task_id]

    def update(self, task_id: str, text: str, *, interrupt: bool) -> None:
        task = self.task(task_id)
        if task.status == "cancelled":
            raise UserError("A cancelled task cannot be updated.")
        if None in task.remote.values():
            raise UserError("Reconcile the unconfirmed remote request before starting new work.")
        active = task.status in ("queued", "running", "waiting")
        if active and not interrupt:
            task.updates.append(text)
            return
        # Replace a pending result turn, but keep delivery of every committed reply.
        self.suppress_notice(task_id)
        history = list(task.history)
        if active:
            history.append({"role": "user", "content": task.input})
        replacement = Job(
            agent=task.agent,
            task_id=task_id,
            input=text,
            history=history,
            notify=task.notify,
            remote=task.remote,
        )
        self.state.tasks[task_id] = replacement
        self.emit(replacement)

    def cancel(self, task_id: str) -> None:
        task = self.task(task_id)
        self.suppress_notice(task_id)
        for delivery in self.state.deliveries:
            if delivery.task_id == task_id:
                self.emit(delivery, "delivery_failed")
        self.state.deliveries = [d for d in self.state.deliveries if d.task_id != task_id]
        if task.status in ("queued", "running", "waiting"):
            task.status = "cancelled"
            task.token = None
            task.decisions.clear()
            task.answers.clear()
            task.updates.clear()
            task.checkpoint = None
            self.emit(task)

    def decide(self, task_id: str, request_id: str, value: bool | str) -> None:
        def apply() -> str:
            job = self.task(task_id)
            decision = next((d for d in job.decisions if d.request.id == request_id), None)
            if job.status != "waiting" or decision is None or decision.approved is not None:
                raise UserError("This request is no longer pending.")
            if isinstance(decision.request, InputRequest) != isinstance(value, str):
                raise UserError("Answer a question or approve or reject a tool call.")
            if isinstance(value, str):
                job.answers[decision.call_id] = value
                decision.approved = True
            else:
                decision.approved = value
            if all(d.approved is not None for d in job.decisions):
                job.status = "queued"
                self.emit(job)
            return task_id

        self.once("decision/" + request_id, (task_id, value), apply)

    def retry(self, job: Job, *, retry_after: float) -> None:
        job.token = None
        job.status = "queued"
        backoff = min(60, 2 ** min(6, job.attempts - 1))
        job.until = self.record.now + max(backoff, retry_after)
        if job.agent is not None:
            self.emit(job)

    def delivered(self, job: Job, *, success: bool) -> None:
        self.state.deliveries.pop(0)
        self.emit(job, "delivered" if success else "delivery_failed")

    def finish(
        self,
        job: Job,
        output: str | None,
        history: list[Any] | None = None,
        *,
        deliver: bool = False,
        timed_out: bool = False,
        allow_notice: bool = True,
    ) -> None:
        if job.delivery is not None:
            self.delivered(job, success=False)
            return
        if job.agent is None:
            self.state.turns.pop(0)
            if history is not None:
                self.state.history = history
            event = self.emit(job, "reply" if output is not None else "reply_failed", output)
            if deliver and job.task_id is not None and output is not None:
                self.state.deliveries.append(
                    Job(run_id=job.run_id, task_id=job.task_id, delivery=event)
                )
            return
        assert job.task_id is not None
        job.token = None
        job.until = 0
        job.checkpoint = None
        job.decisions.clear()
        job.answers.clear()
        if history is not None:
            job.history = history
        if output is not None and job.updates:
            next_job = Job(
                task_id=job.task_id,
                agent=job.agent,
                input=job.updates.pop(0),
                history=job.history,
                updates=job.updates,
                notify=job.notify,
                remote=job.remote,
            )
            self.state.tasks[job.task_id] = next_job
            self.emit(next_job)
            return
        job.status = "completed" if output is not None else "timed_out" if timed_out else "failed"
        job.output = output
        job.updates.clear()
        self.emit(job)
        if job.notify and allow_notice:
            self.state.turns.append(Job(task_id=job.task_id))


def change(record: StoredConversation, operation: Callable[[Queue], _T]) -> _T:
    queue = Queue(record)
    result = operation(queue)
    queue.save()
    return result
