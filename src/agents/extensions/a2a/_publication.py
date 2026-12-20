"""Serialize public A2A updates for one execution, including concurrent tool calls."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeAlias

from a2a.helpers import new_text_part
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Artifact, Task, TaskArtifactUpdateEvent
from a2a.utils.errors import TaskNotCancelableError

A2APublisher: TypeAlias = Callable[[str | Artifact], Awaitable[None]]


class Publication:
    def __init__(self, updater: TaskUpdater, current: Task | None):
        self.updater = updater
        self._ids = {a.artifact_id for a in current.artifacts} if current else set()
        self._send_lock = asyncio.Lock()
        self._closed = False
        # INPUT_REQUIRED closes this publisher but still allows cancellation.
        self._terminal = False
        self._failed = False

    def _artifacts(self, artifacts: list[Artifact]) -> list[TaskArtifactUpdateEvent]:
        # Snapshot the whole batch before yielding to cleanup or sending the first event.
        ids = self._ids.copy()
        events = []
        for artifact in artifacts:
            if (
                not artifact.parts
                or not artifact.artifact_id.strip()
                or artifact.artifact_id in ids
            ):
                raise ValueError("Expected nonempty artifacts with unique IDs within the task")
            ids.add(artifact.artifact_id)
            events.append(
                TaskArtifactUpdateEvent(
                    task_id=self.updater.task_id,
                    context_id=self.updater.context_id,
                    artifact=artifact,
                    append=False,
                    last_chunk=True,
                )
            )
        if not ids:
            raise ValueError("Expected at least one artifact for this task")
        return events

    async def publish(self, update: str | Artifact) -> None:
        try:
            async with self._send_lock:
                if self._closed or self._failed:
                    raise RuntimeError("This A2A publisher is closed")
                if isinstance(update, str):
                    await self.updater.start_work(
                        self.updater.new_agent_message([new_text_part(update)])
                    )
                else:
                    (event,) = self._artifacts([update])
                    await self.updater.event_queue.enqueue_event(event)
                    self._ids.add(event.artifact.artifact_id)
                self.check_active()
        except (Exception, asyncio.CancelledError):
            # A tool can convert a timeout into ordinary output even while waiting for the lock.
            if not self._closed:
                self._failed = True
            raise

    def check_active(self) -> None:
        if self._terminal:
            raise asyncio.CancelledError

    async def close(self) -> None:
        async with self._send_lock:
            self._closed = True
            if self._failed:
                raise RuntimeError("A2A publication failed")
            self.check_active()

    def final_events(self, artifacts: list[Artifact]) -> list[TaskArtifactUpdateEvent]:
        return self._artifacts(artifacts)

    async def finish(self, events: list[TaskArtifactUpdateEvent] | None) -> None:
        async with self._send_lock:
            if self._terminal:
                return
            self._closed = True
            if events is None:
                await self.updater.requires_input(
                    self.updater.new_agent_message([new_text_part("Awaiting application approval")])
                )
            else:
                for event in events:
                    await self.updater.event_queue.enqueue_event(event)
                    self.check_active()
                await self.updater.complete()
                self._terminal = True

    async def invalid_request(self, reason: str, *, paused: bool) -> None:
        async with self._send_lock:
            if self._terminal:
                return
            self._closed = True
            message = self.updater.new_agent_message([new_text_part(reason)])
            if paused:
                await self.updater.requires_input(message)
            else:
                await self.updater.failed(message)
                self._terminal = True

    async def fail(self) -> None:
        if self._terminal:
            return
        async with self._send_lock:
            self._closed = True
            if not self._terminal:
                await self.updater.failed()
                self._terminal = True

    async def cancel(self, queue: EventQueue) -> None:
        # The handler awaits cancel() before stopping the producer. Its unwrapped
        # queue must remain usable while a plugin blocks a producer send.
        if self._terminal:
            raise TaskNotCancelableError()
        self._closed = self._terminal = True
        await TaskUpdater(queue, self.updater.task_id, self.updater.context_id).cancel()
