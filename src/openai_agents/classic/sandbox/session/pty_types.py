from __future__ import annotations

import asyncio
import random
import time as _time
import typing as _typing
from collections import deque as _deque
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass

from ..util.token_truncation import formatted_truncate_text_with_token_count

PTY_YIELD_TIME_MS_MIN = 250
PTY_EMPTY_YIELD_TIME_MS_MIN = 5_000
PTY_YIELD_TIME_MS_MAX = 30_000

PTY_PROCESSES_MAX = 64
PTY_PROCESSES_WARNING = 60
PTY_PROCESSES_PROTECTED_RECENT = 8

PTY_PROCESS_ID_MIN = 1_000
PTY_PROCESS_ID_MAX_EXCLUSIVE = 100_000


async def _settle_pty_cleanup(
    cleanup: Awaitable[None],
    *,
    initial_cancellation: asyncio.CancelledError | None = None,
) -> None:
    cleanup_task = asyncio.ensure_future(cleanup)
    completion = asyncio.create_task(asyncio.wait((cleanup_task,)))
    cancellation = initial_cancellation
    while not completion.done():
        try:
            await asyncio.shield(completion)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error

    completion.result()
    try:
        cleanup_task.result()
    except BaseException:
        if cancellation is not None:
            raise cancellation from None
        raise
    if cancellation is not None:
        raise cancellation from None


@dataclass(frozen=True)
class PtyExecUpdate:
    process_id: int | None
    output: bytes
    exit_code: int | None
    original_token_count: int | None


def clamp_pty_yield_time_ms(yield_time_ms: int) -> int:
    return max(PTY_YIELD_TIME_MS_MIN, min(PTY_YIELD_TIME_MS_MAX, yield_time_ms))


def resolve_pty_write_yield_time_ms(*, yield_time_ms: int, input_empty: bool) -> int:
    normalized = clamp_pty_yield_time_ms(yield_time_ms)
    if input_empty:
        return max(normalized, PTY_EMPTY_YIELD_TIME_MS_MIN)
    return normalized


def allocate_pty_process_id(used_process_ids: set[int]) -> int:
    while True:
        process_id = random.randrange(PTY_PROCESS_ID_MIN, PTY_PROCESS_ID_MAX_EXCLUSIVE)
        if process_id not in used_process_ids:
            return process_id


def process_id_to_prune_from_meta(meta: Sequence[tuple[int, float, bool]]) -> int | None:
    if not meta:
        return None

    by_recency = sorted(meta, key=lambda item: item[1], reverse=True)
    protected = {
        process_id
        for process_id, _last_used, _exited in by_recency[:PTY_PROCESSES_PROTECTED_RECENT]
    }

    lru = sorted(meta, key=lambda item: item[1])

    for process_id, _last_used, exited in lru:
        if process_id in protected:
            continue
        if exited:
            return process_id

    for process_id, _last_used, _exited in lru:
        if process_id not in protected:
            return process_id

    return None


class _PtyEntry(_typing.Protocol):
    last_used: float


class _BufferedPtyEntry(_PtyEntry, _typing.Protocol):
    output_chunks: _deque[bytes]
    output_lock: asyncio.Lock
    output_notify: asyncio.Event
    output_closed: asyncio.Event


_BufferedEntryT = _typing.TypeVar("_BufferedEntryT", bound=_BufferedPtyEntry)


def _prune_pty_entry(
    processes: dict[int, _BufferedEntryT],
    reserved_ids: set[int],
) -> _BufferedEntryT | None:
    if len(processes) < PTY_PROCESSES_MAX:
        return None
    process_id = process_id_to_prune_from_meta(
        [(pid, entry.last_used, entry.output_closed.is_set()) for pid, entry in processes.items()]
    )
    if process_id is None:
        return None
    reserved_ids.discard(process_id)
    return processes.pop(process_id, None)


_EntryT = _typing.TypeVar("_EntryT", bound=_PtyEntry)
_EntryT_contra = _typing.TypeVar("_EntryT_contra", contravariant=True)


class _PtySession(_typing.Protocol[_EntryT_contra]):
    _pty_lock: asyncio.Lock
    _reserved_pty_process_ids: set[int]

    async def _collect_pty_output(
        self, *, entry: _EntryT_contra, yield_time_ms: int, max_output_tokens: int | None
    ) -> tuple[bytes, int | None, bool]: ...

    async def _finalize_pty_update(
        self,
        *,
        process_id: int,
        entry: _EntryT_contra,
        output: bytes,
        original_token_count: int | None,
        output_closed: bool,
    ) -> PtyExecUpdate: ...

    async def _terminate_pty_entry(self, entry: _EntryT_contra) -> None: ...


async def _read_pty_update(
    session: _PtySession[_EntryT],
    entry: _EntryT,
    process_id: int,
    yield_time_s: float | None,
    max_output_tokens: int | None,
    *,
    input_empty: bool | None = None,
) -> PtyExecUpdate:
    """Read initial output, or poll after a write (including an empty write)."""
    if input_empty is None:
        delay = clamp_pty_yield_time_ms(
            10_000 if yield_time_s is None else int(yield_time_s * 1000)
        )
    else:
        delay = resolve_pty_write_yield_time_ms(
            yield_time_ms=250 if yield_time_s is None else int(yield_time_s * 1000),
            input_empty=input_empty,
        )
    output, token_count, closed = await session._collect_pty_output(
        entry=entry, yield_time_ms=delay, max_output_tokens=max_output_tokens
    )
    if input_empty is not None:
        entry.last_used = _time.monotonic()
    return await session._finalize_pty_update(
        process_id=process_id,
        entry=entry,
        output=output,
        original_token_count=token_count,
        output_closed=closed,
    )


async def _terminate_all_pty_entries(
    session: _PtySession[_EntryT], processes: dict[int, _EntryT]
) -> None:
    async with session._pty_lock:
        entries = list(processes.values())
        processes.clear()
        session._reserved_pty_process_ids.clear()
    for entry in entries:
        await session._terminate_pty_entry(entry)


def truncate_text_by_tokens(text: str, max_output_tokens: int | None) -> tuple[str, int | None]:
    return formatted_truncate_text_with_token_count(text, max_output_tokens)
