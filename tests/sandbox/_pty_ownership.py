from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from types import ModuleType
from typing import Any

import pytest

from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.session.pty_output import collect_pty_output
from agents.sandbox.session.pty_types import PtyExecUpdate


@asynccontextmanager
async def hold_pty_update(
    monkeypatch: pytest.MonkeyPatch,
    provider: ModuleType,
    session: BaseSandboxSession,
    operation: Coroutine[Any, Any, PtyExecUpdate],
    *,
    process_id: int = 1234,
) -> AsyncIterator[asyncio.Task[PtyExecUpdate]]:
    # Provider callbacks cannot pause the caller after the last output drain.
    collected = asyncio.Event()
    release = asyncio.Event()

    async def delay_output(**kwargs: Any) -> tuple[bytes, int | None, bool]:
        result = await collect_pty_output(**kwargs)
        collected.set()
        await release.wait()
        return result

    def allocate(used: set[int]) -> int:
        assert process_id not in used
        return process_id

    with monkeypatch.context() as ids:
        ids.setattr(provider, "allocate_pty_process_id", allocate)
        with monkeypatch.context() as patch:
            patch.setattr(provider, "collect_pty_output", delay_output)
            pending = asyncio.create_task(operation)
            try:
                await asyncio.wait_for(collected.wait(), timeout=5)
            except BaseException:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                raise
        try:
            await asyncio.wait_for(session.pty_terminate_all(), timeout=5)
            yield pending
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), timeout=5)
