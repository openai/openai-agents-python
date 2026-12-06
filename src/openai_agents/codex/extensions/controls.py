"""Compose required and advisory application input checks."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from threading import BoundedSemaphore
from typing import TYPE_CHECKING

from openai_agents.codex._tool_policy import _apply_policy
from openai_agents.codex.messages import InputCheck

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent

__all__ = ["checked_agent"]

_advisories: set[asyncio.Task[None]] = set()
_advisory_slots = BoundedSemaphore(32)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _AdvisoryInputCheck:
    check: InputCheck

    async def __call__(self, value: str) -> bool:
        return await self.check(value)


def _is_required_input_check(check: InputCheck | None) -> bool:
    """Ordinary callbacks are required; advisory-only compositions are not."""
    return check is not None and not isinstance(check, _AdvisoryInputCheck)


async def _checks(checks: Sequence[InputCheck], value: str, timeout: float) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    for check in checks:
        decision: bool = await _apply_policy(
            check, value, deadline=deadline, tool_name="guardrail", call_id="check"
        )
        if decision is not True:
            return False
    return True


async def _observe(check: InputCheck, value: str, timeout: float) -> None:
    task = asyncio.current_task()
    assert task is not None
    timer = asyncio.get_running_loop().call_later(timeout, task.cancel)
    try:
        await check(value)
    except (Exception, asyncio.CancelledError):
        # Advisory failures contain no authority and may contain private payloads.
        pass
    finally:
        timer.cancel()


def _finished(task: asyncio.Task[None]) -> None:
    _advisories.discard(task)
    _advisory_slots.release()
    if not task.cancelled():
        task.exception()


def checked_agent(
    agent: Agent,
    *,
    input_checks: Sequence[InputCheck] = (),
    advisory_inputs: Sequence[InputCheck] = (),
    timeout: float = 30,
) -> Agent:
    """Add required input checks and independent advisory observations to an Agent.

    Use async text checks returning bool, as with Agent.input_check.

    Required checks finish before submission or saving. Agent.input_check remains required.

    The 30-second admission deadline still applies if this helper requests a longer timeout.

    Each advisory starts after this helper's required checks pass and gets its own timeout.

    Advisory results and exceptions never approve or veto work, or suppress sibling checks.

    Keep application audit records inside callbacks, independently of model history.

    A per-run check can reject input after observers start. Turn cancellation does not join them.

    At expiry, cancellation is requested. Callbacks must yield and cooperate with cancellation.

    Up to 32 live observations retain ownership and separate capacity until their callbacks exit.

    At capacity, skipped observations produce a fixed warning without changing admission.

    Checks must not perform protected effects. Rebind required checks on resume.

    Advisory-only compositions never satisfy a required resume binding.
    """
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Supply a finite positive policy timeout")
    required, advisory = tuple(input_checks), tuple(advisory_inputs)
    if agent.input_check is not None:
        required = (agent.input_check, *required)
    if any(not callable(check) for check in (*required, *advisory)):
        raise TypeError("Supply callable input checks")

    async def input_check(value: str) -> bool:
        if not await _checks(required, value, timeout):
            return False
        for check in advisory:
            if not _advisory_slots.acquire(blocking=False):
                _logger.warning("Advisory input check capacity exhausted; observation not started")
                continue
            observer = _observe(check, value, timeout)
            try:
                task = asyncio.create_task(observer)
            except Exception:
                observer.close()
                _advisory_slots.release()
                _logger.warning("Advisory input check could not start")
                continue
            _advisories.add(task)
            task.add_done_callback(_finished)
        return True

    if not required and not advisory:
        return replace(agent)
    composed: InputCheck = input_check
    if not any(_is_required_input_check(check) for check in required):
        composed = _AdvisoryInputCheck(composed)
    return replace(agent, input_check=composed)
