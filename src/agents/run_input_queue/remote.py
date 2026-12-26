"""Live user input shared between processes."""

from __future__ import annotations

import asyncio
import hashlib
import math
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter

from ..exceptions import (
    UserError,
    _detach_data_redacted_error_traceback,
    _mark_error_data_redacted,
    _prepare_data_redacted_error,
    _raise_data_redacted_error,
)
from ..memory.session import await_session_mutation

if TYPE_CHECKING:
    from ..run_internal.live_input import RemoteConsumer

_T = TypeVar("_T")
_Kind = Literal["input", "steer"]
_P = ParamSpec("_P")


def _safe_errors(
    method: Callable[_P, Coroutine[Any, Any, _T]],
) -> Callable[_P, Coroutine[Any, Any, _T]]:
    """Keep records, producer arguments and adapter instances out of queue failure frames."""

    @wraps(method)
    async def call(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await method(*args, **kwargs)
        except asyncio.CancelledError as cancellation:
            failure = _prepare_data_redacted_error(cancellation)
        except UserError as error:
            _mark_error_data_redacted(error)
            _detach_data_redacted_error_traceback(error)
            failure = error
        del args, kwargs
        _raise_data_redacted_error(failure)

    return call


@_safe_errors
async def _await_queue_mutation(operation: Coroutine[Any, Any, _T]) -> _T:
    # The waiter can be cancelled independently of the protected storage operation.
    return await await_session_mutation(operation)


async def _storage_call(operation: Coroutine[Any, Any, _T]) -> _T:
    # A cancelled adapter future is a storage failure. Cancellation of the caller
    # still propagates through gather and waits for the adapter to unwind.
    result: _T | BaseException = (await asyncio.gather(operation, return_exceptions=True))[0]
    if isinstance(result, asyncio.CancelledError):
        raise ConnectionError("Queue storage operation was cancelled.")
    if isinstance(result, BaseException):
        raise result
    return result


def _size(text: str) -> int:
    try:
        return len(text.encode())
    except UnicodeEncodeError:
        pass
    raise UserError("Live input and message IDs must be valid UTF-8.")


@dataclass(frozen=True)
class RunInputMessage:
    """One remote input, identified independently of its text.

    Attributes:
        id: Producer-supplied or SDK-generated message ID, scoped to this queue.
        sequence: Position assigned when the enqueue commits. Concurrent producers
            can finish their calls in a different order.
        kind: ``"input"`` for a follow-up or ``"steer"`` for a correction. A correction
            can still be pending even if it interrupted a model request.
        text: User input. Treat it as private conversation data.
    """

    id: str
    sequence: int
    kind: _Kind
    text: str


@dataclass(frozen=True)
class RunInputRecovery:
    """Snapshot returned by ``RemoteRunInputQueue.inspect_recovery()``.

    Attributes:
        generation: Ownership generation to pass to ``recover()``.
        revision: Version of this exact snapshot. Even a new arrival can change it.
        active: Whether the store records an owner. A crashed worker can still own
            the queue, so check the worker's status independently.
        pending: Unread messages in enqueue order.
        applying: Messages reserved for processing. Reconcile their effects with
            the Session, saved run state and application records before recovery.
        interrupted: Transfer candidates held only by the inspecting instance.
            They can overlap with stored messages. Reconcile by ID before reuse.
    """

    generation: int
    revision: str
    active: bool
    pending: tuple[RunInputMessage, ...]
    applying: tuple[RunInputMessage, ...]
    interrupted: tuple[RunInputMessage, ...] = ()


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Entry(_Record):
    id: str
    sequence: int = Field(gt=0)
    kind: _Kind
    size: int = Field(ge=0, le=65536)
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    applying: bool


_INDEX = TypeAdapter(list[_Entry])


def _digest(kind: _Kind, text: str) -> str:
    return hashlib.sha256(kind.encode() + b":" + text.encode()).hexdigest()


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and _size(value) <= 128


class _Head(_Record):
    version: int = Field(ge=1, le=1)
    revision: str
    generation: int = Field(ge=0)
    sequence: int = Field(ge=0)
    last_drain: str | None
    owner: str | None
    request: str | None
    steer_sequence: int = Field(ge=0)
    settled: int = Field(ge=0)

    def validate_head(self) -> None:
        if not self.revision or (self.request is not None and not self.owner):
            raise ValueError
        if self.owner is not None and (not self.owner or not self.generation):
            raise ValueError
        if self.steer_sequence > self.sequence or self.settled > self.sequence:
            raise ValueError

    def check_owner(self, owner: str) -> None:
        if self.owner != owner:
            raise UserError("Remote input queue ownership changed.")


class _State(_Head):
    """A bounded outstanding index. Payloads and receipts are read separately by ID."""

    entries: list[_Entry] = Field(max_length=64)
    _texts: dict[str, str] = PrivateAttr(default_factory=dict)
    _receipt: bytes | None = PrivateAttr(default=None)
    _removed: list[_Entry] = PrivateAttr(default_factory=list)

    def validate_record(self) -> None:
        self.validate_head()
        prior = 0
        seen: set[str] = set()
        for item in self.entries:
            if (
                not _valid_id(item.id)
                or item.id in seen
                or not prior < item.sequence <= self.sequence
            ):
                raise ValueError
            seen.add(item.id)
            prior = item.sequence
        if (
            self.sequence != self.settled + len(self.entries)
            or sum(e.size for e in self.entries) > 65536
        ):
            raise ValueError

    def message(self, entry: _Entry) -> RunInputMessage:
        return RunInputMessage(entry.id, entry.sequence, entry.kind, self._texts[entry.id])

    def settle(self, ids: set[str]) -> None:
        self._removed = [e for e in self.entries if e.id in ids]
        self.entries = [e for e in self.entries if e.id not in ids]
        self.settled += len(self._removed)

    def matches_exclusive_write(self, current: _State) -> bool:
        # During an owned run or an exclusive prefix transfer, producers can
        # advance the revision without changing the result of this write.
        appended = current.entries[len(self.entries) :]
        return (
            current.generation == self.generation
            and current.owner == self.owner
            and current.request == self.request
            and current.last_drain == self.last_drain
            and current.settled == self.settled
            and current.entries[: len(self.entries)] == self.entries
            and current.sequence == self.sequence + len(appended)
            and all(
                entry.sequence == self.sequence + offset and not entry.applying
                for offset, entry in enumerate(appended, 1)
            )
        )


class RemoteRunInputQueue(ABC):
    """Share one run's live input across processes using an application-owned store.

    Use a shared SQLite file for processes on one host or a service such as Redis
    for producers on other machines. For a single event loop, use
    ``InMemoryRunInputQueue`` (also exported as ``RunInputQueue``).

    Bind each instance to one authorized tenant and run. Call ``super().__init__()``
    and implement only ``read_fields()`` and ``commit()``. The SDK manages message
    ordering, duplicate detection, ownership and steering. Configure bounded storage
    timeouts, keep clients open through cleanup and prevent record expiry, eviction
    or reuse while callers can still access the key.

    Pass the receiver to ``RunConfig(input_queue=queue)``. One worker consumes input
    at a time. ``Runner.run()`` and ``Runner.run_sync()`` acquire ownership automatically.
    For streaming, see ``consumer()``. Other processes can use separate instances
    bound to the same key to call ``await sender.add_input(text)`` or
    ``await sender.steer(text)`` without acquiring ownership.

    Both operations share a limit of 64 outstanding messages and 64 KiB of UTF-8
    text, including messages being applied. A guardrail rejection, approval pause,
    stop or turn limit can leave messages unread. Save the authorized queue key
    alongside a paused ``RunState`` and reconnect on resume. The state does not
    include the unread queue. If the owner crashes, see ``inspect_recovery()``.

    Args:
        poll_interval: Positive, finite seconds between checks for steering during
            an interruptible model request. Defaults to 0.25. Each poll can read
            only the run header. Follow-ups are checked at eligible turn boundaries.
    """

    def __init__(self, *, poll_interval: float = 0.25) -> None:
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("poll_interval must be positive and finite.")
        self._poll_interval = poll_interval
        self._consumer: RemoteConsumer | None = None
        self._busy = False
        self._interrupted: tuple[RunInputMessage, ...] = ()

    @property
    def interrupted_transfer(self) -> tuple[RunInputMessage, ...]:
        """Return local candidates from an interrupted drain or regular result handoff.

        Inspect this instance before discarding it after a cancellation or uncertain
        write. The store may already have committed the transfer. Check each ID against
        durable records before replaying it. These candidates do not survive a crash.
        While they remain, this instance refuses another consumer or drain.
        """
        return self._interrupted

    @_safe_errors
    async def _claim(self) -> None:
        if self._interrupted:
            raise UserError("Reconcile interrupted_transfer before using a new queue instance.")
        if self._busy:
            raise UserError("An active run owns the remote input queue.")
        self._busy = True

    @abstractmethod
    async def read_fields(self, names: Sequence[str]) -> dict[str, bytes]:
        """Fetch selected fields for this run from one consistent snapshot.

        Return opaque bytes under the requested names, omitting absent fields.
        Use a consistent source shared by all workers. Raise on failure. Never
        translate a timeout into an empty result. The SDK chooses all field names
        and owns their encoding, including the per-message keys.
        """

    @abstractmethod
    async def commit(
        self, expected_head: bytes | None, changes: Mapping[str, bytes | None], *, notify: bool
    ) -> bool:
        """Apply a field patch atomically if the current ``head`` matches exactly.

        An expected value of ``None`` requires absence. Every patch supplies a new
        ``head``. Set the specified fields, delete those mapped to ``None`` and
        preserve everything else. Compare and update within a single transaction
        or script. Return ``False`` only on a definite conflict with no changes.
        Return ``True`` after commit and raise on an unknown result. Disable
        transparent retries that could turn a lost reply into a false conflict.

        Polling adapters can ignore ``notify``. Notification adapters should wake
        listeners on a successful commit when this flag is true. Never publish
        message text or credentials.
        """

    async def watch_changes(self) -> AsyncGenerator[None, None]:
        """Yield wakeups for an interruptible request. Override for push delivery.

        The runner reads the header after each yield. A push adapter should
        yield after subscribing, on reconnect and periodically to cover lost
        notifications. Release subscription resources when the generator closes.
        """
        while True:
            await asyncio.sleep(self._poll_interval)
            yield

    async def _fields(self, names: Sequence[str]) -> dict[str, bytes]:
        try:
            fields = await _storage_call(self.read_fields(names))
            if all(isinstance(v, bytes) and len(v) <= 1024 * 1024 for v in fields.values()):
                return fields
        except Exception:
            # Raise outside the handler so __context__ cannot retain private adapter data.
            pass
        raise UserError("Cannot read the remote input queue. Check storage and record format.")

    @_safe_errors
    async def _head(self) -> _Head:
        try:
            fields = await self._fields(["head"])
            head = _Head.model_validate_json(fields["head"])
            head.validate_head()
            return head
        except Exception:
            pass
        raise UserError("Cannot read the remote input queue header.")

    @_safe_errors
    async def _read(
        self, *, with_text: bool = False, message_id: str | None = None
    ) -> tuple[bytes | None, _State]:
        names = ["head", "index"]
        if message_id is not None:
            names.append("receipt:" + message_id)
        try:
            for _ in range(32):
                fields = await self._fields(names)
                if not fields:
                    return None, _State(
                        version=1,
                        revision="absent",
                        generation=0,
                        sequence=0,
                        last_drain=None,
                        owner=None,
                        request=None,
                        entries=[],
                        steer_sequence=0,
                        settled=0,
                    )
                data = fields["head"]
                head = _Head.model_validate_json(data)
                state = _State(**head.model_dump(), entries=_INDEX.validate_json(fields["index"]))
                state.validate_record()
                if message_id is not None:
                    state._receipt = fields.get("receipt:" + message_id)
                    if state._receipt is not None and len(state._receipt) != 64:
                        raise ValueError
                if with_text and state.entries:
                    # The index and bodies must belong to the same revision.
                    bodies = await self._fields(["head", *("text:" + e.id for e in state.entries)])
                    if bodies["head"] != data:
                        continue
                    for entry in state.entries:
                        body = bodies["text:" + entry.id]
                        text = body.decode()
                        if len(body) != entry.size or _digest(entry.kind, text) != entry.digest:
                            raise ValueError
                        state._texts[entry.id] = text
                return data, state
        except Exception:
            # Storage and validation errors can include user text or credentials.
            pass
        raise UserError("Cannot read the remote input queue. Check storage and record format.")

    async def _settle_fields(self, state: _State, changes: dict[str, bytes | None]) -> None:
        # Use a fixed-size ring so eviction needs only the affected slots.
        start = state.settled - len(state._removed)
        slots = [f"slot:{n % 256}" for n in range(start, state.settled)]
        old = await self._fields(slots) if state.settled > 256 else {}
        for offset, (slot, entry) in enumerate(zip(slots, state._removed, strict=True)):
            if start + offset >= 256:
                try:
                    expired = old[slot].decode()
                    if not _valid_id(expired):
                        raise ValueError
                except (KeyError, ValueError):
                    break
                changes["receipt:" + expired] = None
            changes[slot] = entry.id.encode()
            changes["receipt:" + entry.id] = entry.digest.encode()
            changes["text:" + entry.id] = None
        else:
            return
        raise UserError("Cannot read the remote input queue receipt window.")

    @_safe_errors
    async def _update(
        self,
        change: Callable[[_State], _T],
        *,
        owner: str | None = None,
        committed: Callable[[_State, _State], bool] | None = None,
        on_conflict: Callable[[], None] | None = None,
        with_text: bool = False,
        message_id: str | None = None,
    ) -> _T:
        for _ in range(32):
            data, state = await self._read(with_text=with_text, message_id=message_id)
            if owner is not None:
                state.check_owner(owner)
            before = _INDEX.dump_json(state.entries)
            sequence = state.sequence
            result = change(state)
            if message_id is not None and state.sequence == sequence:
                # A duplicate submission must not retarget or wake a later request.
                return result
            changes: dict[str, bytes | None] = {}
            index = _INDEX.dump_json(state.entries)
            if data is None or index != before:
                changes["index"] = index
            if message_id is not None:
                changes["text:" + message_id] = state._texts[message_id].encode()
            if state._removed:
                await self._settle_fields(state, changes)
            if not changes and data == state.model_dump_json(exclude={"entries"}).encode():
                return result
            state.revision = uuid4().hex
            changes["head"] = state.model_dump_json(exclude={"entries"}).encode()
            notify = state.steer_sequence > sequence
            try:
                applied = await _storage_call(self.commit(data, changes, notify=notify))
            except Exception:
                # A lost reply is not evidence of a failed commit.
                applied = None
            if applied is True:
                return result
            if applied is not False:
                _, current = await self._read(message_id=message_id)
                if (
                    current.revision == state.revision
                    or (owner is not None and state.matches_exclusive_write(current))
                    or (committed is not None and committed(state, current))
                ):
                    return result
                raise UserError("Queue write outcome unknown. Inspect recovery before retrying.")
            if on_conflict is not None:
                on_conflict()
            await asyncio.sleep(0)
        raise UserError("Too much contention on the remote input queue.")

    @_safe_errors
    async def add_input(self, text: str, *, message_id: str | None = None) -> str:
        """Queue a follow-up without interrupting model or tool execution.

        Return the message ID once the queue accepts the text. The runner checks
        input guardrails before sending it to the model. Acceptance does not guarantee
        delivery before the run ends.

        Supply a stable ``message_id`` of 1 to 128 UTF-8 bytes before the first attempt
        if you may retry. Otherwise the SDK generates one. Retrying the same operation
        with the same ID and text returns that ID while the message is outstanding or
        among the last 256 settled IDs. Reusing a remembered ID for different text or
        a different operation raises ``UserError``. Use distinct IDs for separate
        messages even when their text is identical.
        """
        return await self._enqueue(text, message_id, "input")

    @_safe_errors
    async def steer(self, text: str, *, message_id: str | None = None) -> str:
        """Queue a correction and ask the runner to interrupt the current model request.

        The same limits, ID rules and return value as ``add_input()`` apply. A returned
        ID acknowledges the correction. The runner can interrupt only a replay-safe
        request that is still current when it notices the correction. A delayed signal
        cannot interrupt a later request. Tools can finish and the correction can
        remain queued for a later turn.

        Already delivered stream events remain visible. Interrupted requests consume
        turns and may incur charges even if no token usage is reported.
        """
        return await self._enqueue(text, message_id, "steer")

    async def _enqueue(self, text: str, message_id: str | None, kind: _Kind) -> str:
        if not isinstance(text, str):
            raise TypeError("Live input must be a string")
        key = uuid4().hex if message_id is None else message_id
        if not _valid_id(key):
            raise UserError("message_id must contain 1 to 128 UTF-8 bytes.")
        # Normalize str enums to their serialized value before constructing field names.
        key = str.encode(key).decode()
        if len(text) > 65536:
            raise UserError("Live input is limited to 64 KiB of UTF-8 text.")
        size = _size(text)
        if size > 65536:
            raise UserError("Live input is limited to 64 KiB of UTF-8 text.")
        digest = _digest(kind, text)
        target: str | None = None
        first = True

        def append(state: _State) -> str:
            nonlocal target, first
            if first:
                # Never retarget a delayed correction when a concurrent write wins.
                target = state.request if kind == "steer" else None
                first = False
            prior = state._receipt
            for entry in state.entries:
                if entry.id == key:
                    prior = entry.digest.encode()
                    break
            if prior is not None:
                if prior != digest.encode():
                    raise UserError("message_id was already used for different input.")
                return key
            if len(state.entries) >= 64 or size + sum(e.size for e in state.entries) > 65536:
                raise UserError(
                    "Live input is limited to 64 pending messages and 64 KiB of UTF-8 text."
                )
            state.sequence += 1
            state._texts[key] = text
            if target is not None and target == state.request:
                state.steer_sequence = state.sequence
            state.entries.append(
                _Entry(
                    id=key,
                    sequence=state.sequence,
                    kind=kind,
                    size=size,
                    digest=digest,
                    applying=False,
                )
            )
            return key

        def committed(_: _State, state: _State) -> bool:
            return (
                any(e.id == key and e.digest == digest for e in state.entries)
                or state._receipt == digest.encode()
            )

        return await self._update(append, committed=committed, message_id=key)

    @_safe_errors
    async def get_pending_input(self) -> list[RunInputMessage]:
        """Read unread messages in enqueue order without reserving or removing them.

        Other workers can change the queue after this read. Messages being applied
        are excluded. Use ``inspect_recovery()`` to see both groups.
        """
        _, state = await self._read(with_text=True)
        return [state.message(entry) for entry in state.entries if not entry.applying]

    @staticmethod
    def _require_idle(state: _State) -> None:
        if state.owner is not None:
            raise UserError("An active run owns the remote input queue.")
        if any(e.applying for e in state.entries):
            raise UserError("Unresolved input requires explicit recovery before continuing.")

    @_safe_errors
    async def take_pending_input(self) -> list[RunInputMessage]:
        """Remove and return all unread messages in order from an idle queue.

        Raises ``UserError`` if another run owns the queue or messages still need
        reconciliation. A crash after removal can lose the returned messages.
        For a durable handoff, use ``get_pending_input()`` and ``confirm_transfer()``.
        If this call is interrupted, inspect ``interrupted_transfer`` on this instance.
        """

        operation = uuid4().hex
        snapshot: list[RunInputMessage] = []

        def take(state: _State) -> list[RunInputMessage]:
            snapshot.clear()
            self._require_idle(state)
            state.last_drain = operation
            snapshot.extend(state.message(e) for e in state.entries)
            state.settle({m.id for m in snapshot})
            return snapshot

        await self._claim()
        try:
            return await _await_queue_mutation(
                self._update(
                    take,
                    committed=lambda _, state: state.last_drain == operation,
                    on_conflict=snapshot.clear,
                    with_text=True,
                )
            )
        except BaseException:
            self._interrupted = tuple(snapshot)
            raise
        finally:
            self._busy = False

    @_safe_errors
    async def confirm_transfer(self, message_ids: Sequence[str]) -> None:
        """Remove an ordered prefix after durably transferring the messages.

        Exclude competing consumers for the whole transfer. Read the pending messages,
        stage their text with ``state.add_input()`` when the paused state allows it,
        then save the state and ordered message IDs together. Pass just those IDs here.
        For a single ID, pass ``[message_id]``. A bare string raises ``UserError``.
        Messages appended after the prefix stay queued.

        An active owner, unresolved work or a changed prefix raises ``UserError``.
        If confirmation is uncertain, reconcile the saved IDs against the queue before
        resuming or transferring more messages.
        """
        if isinstance(message_ids, str):
            raise UserError("Pass [message_id] instead of a single string for message_ids.")
        prefix = list(message_ids)

        def confirm(state: _State) -> None:
            self._require_idle(state)
            if [e.id for e in state.entries[: len(prefix)]] != prefix:
                raise UserError("Pending input changed. Reconcile the saved transfer.")
            state.settle(set(prefix))

        await self._update(confirm, committed=_State.matches_exclusive_write)

    @_safe_errors
    async def inspect_recovery(self) -> RunInputRecovery:
        """Read the queue's ownership and outstanding messages without changing them.

        Use the returned generation and revision together for ``recover()``. Taking a
        snapshot does not stop an active worker or prevent new submissions.
        """
        _, state = await self._read(with_text=True)
        return RunInputRecovery(
            state.generation,
            state.revision,
            state.owner is not None,
            tuple(state.message(e) for e in state.entries if not e.applying),
            tuple(state.message(e) for e in state.entries if e.applying),
            self._interrupted,
        )

    @_safe_errors
    async def recover(
        self,
        *,
        generation: int,
        revision: str,
        dispositions: Mapping[str, Literal["retry", "settle"]],
    ) -> None:
        """Release a stopped owner and reconcile every message being applied.

        Restrict this operation to authorized operators. Stop the old worker first.
        Queue ownership cannot prevent that worker from calling a model, writing to
        a Session or running a tool. Leave unresolved outcomes blocked until you have
        independent evidence of what happened.

        Pass ``generation`` and ``revision`` from the same ``inspect_recovery()`` snapshot.
        Supply one disposition per ID in ``snapshot.applying``. Use ``"retry"`` to return
        proven untouched messages to the queue and ``"settle"`` to remove messages
        already transferred. Use an empty mapping if no messages are being applied.
        A stale snapshot or mismatched set of decisions raises ``UserError``. Inspect
        again before making a new decision.
        """
        decisions = dict(dispositions)

        def repair(state: _State) -> None:
            if (state.generation, state.revision) != (generation, revision):
                raise UserError("Stale queue recovery snapshot.")
            if set(decisions) != {e.id for e in state.entries if e.applying} or any(
                d not in ("retry", "settle") for d in decisions.values()
            ):
                raise UserError("Resolve every uncertain message exactly once.")
            state.settle({k for k, d in decisions.items() if d == "settle"})
            for entry in state.entries:
                entry.applying = False
            state.generation += 1
            state.owner = state.request = None

        await self._update(repair)

    @asynccontextmanager
    async def consumer(self) -> AsyncIterator[None]:
        """Reserve one streamed run on the current event loop.

        Enter before calling ``Runner.run_streamed()`` so ownership is checked before
        the runner prepares the input or resumes a saved state. Use the same queue
        instance in the run configuration and consume all events inside the scope::

            async with queue.consumer():
                result = Runner.run_streamed(
                    agent, prompt, run_config=RunConfig(input_queue=queue)
                )
                async for event in result.stream_events():
                    await handle(event)

        Wait for the context to exit before publishing the answer or closing the
        storage client. Cleanup can still fail. For a regular run, pass the queue
        directly to the runner and let it manage this scope.
        """
        from ..run_internal.live_input import RemoteConsumer

        binding = RemoteConsumer(self)
        acquired = False

        def acquire(state: _State) -> None:
            self._require_idle(state)
            state.generation += 1
            state.owner = binding.owner

        async def reserve() -> None:
            nonlocal acquired
            await self._update(acquire, committed=lambda _, state: state.owner == binding.owner)
            acquired = True

        failed = True
        try:
            await self._claim()
        except BaseException:
            binding = cast(Any, None)
            self = cast(Any, None)
            raise
        try:
            await _await_queue_mutation(reserve())
            self._consumer = binding
            yield
            failed = False
        finally:
            self._consumer = None
            try:
                if acquired:
                    try:
                        await _await_queue_mutation(binding.close())
                    except BaseException:
                        self._interrupted = binding.handoff
                        if not failed:
                            raise
            finally:
                self._busy = False
                # The async generator frame can escape on a storage failure.
                binding = cast(Any, None)
                self = cast(Any, None)

    def _bind(self) -> RemoteConsumer:
        binding = self._consumer
        if binding is None:
            raise UserError("Wrap run_streamed and its events in async with queue.consumer().")
        binding.start()
        return binding
