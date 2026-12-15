from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from agents import Agent, GuardrailFunctionOutput, OutputGuardrailTripwireTriggered, UserError
from agents.decorators import input_guardrail, output_guardrail
from agents.extensions import background
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

from .utils.cancellation import task_expecting_cancellation


class Watch:
    """A store with a controllable clock. Only a successful exit commits the snapshot."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiting = asyncio.Event()
        self.state = background.ReplyState(
            history=[{"role": "user", "content": "Tell me when it's back."}],
            agent_name="Inventory",
            output="The blue phone is available.",
            now=100,
        )
        self.allowed = True

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[background.ReplyState | None]:
        async with self.lock:
            if not self.allowed:
                yield None
                return
            state = replace(self.state)
            if state.claim is not None:
                self.waiting.set()
            yield state
            self.state = state


def supervisor(
    text: str = "It's back.",
) -> tuple[Agent, ScriptedModel, asyncio.Event, asyncio.Event]:
    started, finish = asyncio.Event(), asyncio.Event()

    async def respond(call: ModelCall):
        started.set()
        await finish.wait()
        return [assistant_message(text)]

    model = ScriptedModel(
        [[function_call("read_background_result", {}, call_id="read")], ModelStep.respond(respond)]
    )
    return Agent(name="Assistant", model=model), model, started, finish


async def test_two_reconnects_share_one_checked_reply() -> None:
    watch = Watch()
    agent, model, started, finish = supervisor()
    primary = asyncio.create_task(
        background.get_or_prepare_reply(agent, transaction=watch.transaction)
    )
    await asyncio.wait_for(started.wait(), 2)
    assert not watch.lock.locked()
    reader = Agent(name="Assistant", model=ScriptedModel([]))
    secondary = asyncio.create_task(
        background.get_or_prepare_reply(reader, transaction=watch.transaction)
    )
    await asyncio.wait_for(watch.waiting.wait(), 2)
    finish.set()
    assert await asyncio.wait_for(asyncio.gather(primary, secondary), 2) == ["It's back."] * 2
    assert watch.state.reply == "It's back." and watch.state.claim is None
    assert len(model.calls) == 2  # A tool read and a final answer.
    watch.allowed = False
    assert await background.get_or_prepare_reply(reader, transaction=watch.transaction) is None


async def test_cached_reply_is_bound_to_the_approved_inputs() -> None:
    watch = Watch()
    agent, model, _, finish = supervisor()
    finish.set()
    await background.get_or_prepare_reply(agent, transaction=watch.transaction)
    original = watch.state
    for changed in (
        replace(original, history=[]),
        replace(original, agent_name="Billing"),
        replace(original, output="The red phone is available."),
    ):
        watch.state = changed
        assert await background.get_or_prepare_reply(agent, transaction=watch.transaction) is None
    watch.state = original
    assert (
        await background.get_or_prepare_reply(agent, transaction=watch.transaction) == "It's back."
    )
    assert len(model.calls) == 2


async def test_waiter_does_not_claim_a_different_conversation_snapshot() -> None:
    watch = Watch()
    watch.state = replace(watch.state, claim="other-worker", claim_until=watch.state.now + 5)
    agent, model, _, finish = supervisor()
    finish.set()
    waiter = asyncio.create_task(
        background.get_or_prepare_reply(agent, transaction=watch.transaction)
    )
    await asyncio.wait_for(watch.waiting.wait(), 2)
    watch.state = replace(watch.state, history=[], claim=None, claim_until=0)
    assert await asyncio.wait_for(waiter, 2) is None
    assert not model.calls and watch.state.reply is None


@pytest.mark.parametrize("cancel", [True, False])
async def test_an_expired_worker_cannot_overwrite_or_release_its_successor(cancel: bool) -> None:
    watch = Watch()
    slow, _, started, finish = supervisor("Old answer.")
    first = asyncio.create_task(
        background.get_or_prepare_reply(slow, transaction=watch.transaction, lease_seconds=5)
    )
    await asyncio.wait_for(started.wait(), 2)
    watch.state.now += 5
    fast, _, active, save = supervisor("Current answer.")
    second = asyncio.create_task(
        background.get_or_prepare_reply(fast, transaction=watch.transaction)
    )
    await asyncio.wait_for(active.wait(), 2)
    if cancel:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        finish.set()
        assert await first is None
    assert watch.state.reply is None
    save.set()
    assert await second == watch.state.reply == "Current answer."


@pytest.mark.parametrize("change", ["revoked", "changed", "expired"])
async def test_prepared_text_is_discarded_if_no_longer_valid(change: str) -> None:
    watch = Watch()
    agent, _, started, finish = supervisor()
    task = asyncio.create_task(
        background.get_or_prepare_reply(agent, transaction=watch.transaction)
    )
    await asyncio.wait_for(started.wait(), 2)
    if change == "revoked":
        watch.allowed = False
    elif change == "changed":
        watch.state = replace(watch.state, output="The red phone is available.")
    else:
        watch.state.now = watch.state.claim_until
    finish.set()
    assert await task is None
    assert watch.state.reply is None


async def test_cancellation_releases_only_the_callers_claim() -> None:
    watch = Watch()
    agent, _, started, _ = supervisor()
    owner = asyncio.create_task(
        background.get_or_prepare_reply(agent, transaction=watch.transaction)
    )
    await asyncio.wait_for(started.wait(), 2)
    other, model, _, finish = supervisor()
    waiter = asyncio.create_task(
        background.get_or_prepare_reply(other, transaction=watch.transaction)
    )
    await asyncio.wait_for(watch.waiting.wait(), 2)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert watch.state.claim is not None and not model.calls
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert watch.state.reply is None and watch.state.claim is None
    finish.set()
    assert (
        await background.get_or_prepare_reply(other, transaction=watch.transaction) == "It's back."
    )


@pytest.mark.parametrize("stage", ["model", "guardrail", "missing_read", "input_trip"])
async def test_repeat_cancel_holds_the_reply_claim_until_cleanup_finishes(stage: str) -> None:
    watch = Watch()
    started, cleaning, release, closed = (asyncio.Event() for _ in range(4))

    async def block() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            closed.set()

    async def respond(call: ModelCall):
        if stage in ("model", "input_trip"):
            await block()
        return [assistant_message("It's back.")]

    @input_guardrail(run_in_parallel=True)
    async def reject(ctx, agent, text):
        await started.wait()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    @output_guardrail
    async def check(ctx, agent, output) -> GuardrailFunctionOutput:
        await block()
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=False)

    # Skipping the required read makes the extension reject output before the disconnect.
    model = (
        ScriptedModel([[assistant_message("Skipped read.")]])
        if stage == "missing_read"
        else ScriptedModel(
            [
                [function_call("read_background_result", {}, call_id="read")],
                ModelStep.respond(respond),
            ]
        )
    )
    agent = Agent(name="Assistant", model=model, output_guardrails=[check])
    if stage == "input_trip":
        agent = agent.clone(
            model=ScriptedModel([ModelStep.respond(respond)]), input_guardrails=[reject]
        )
    owner = task_expecting_cancellation(
        background.get_or_prepare_reply(agent, transaction=watch.transaction),
        message="disconnect",
    )
    try:
        await asyncio.wait_for(
            (cleaning if stage in ("missing_read", "input_trip") else started).wait(), 3
        )
        owner.cancel("disconnect")
        await asyncio.wait_for(cleaning.wait(), 3)
        owner.cancel("shutdown")
        done, _ = await asyncio.wait({owner}, timeout=0.05)
        assert not done and watch.state.claim is not None
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, 3)
    assert closed.is_set() and watch.state.claim is None and watch.state.reply is None


@pytest.mark.parametrize("stage", ["claim", "save"])
async def test_cancellation_during_a_transaction_does_not_strand_the_claim(stage: str) -> None:
    watch = Watch()
    paused = asyncio.Event()

    @asynccontextmanager
    async def delayed() -> AsyncIterator[background.ReplyState | None]:
        async with watch.transaction() as state:
            yield state
            if stage == "save" and state is not None and state.reply:
                paused.set()
                await asyncio.Event().wait()  # Cancellation rolls back the save.
        if stage == "claim" and watch.state.claim:
            paused.set()
            await asyncio.Event().wait()  # The claim has already committed.

    first, _, _, finish = supervisor("Never saved.")
    finish.set()
    task = asyncio.create_task(background.get_or_prepare_reply(first, transaction=delayed))
    await asyncio.wait_for(paused.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert watch.state.reply is None and watch.state.claim is None
    other, _, _, send = supervisor()
    send.set()
    assert (
        await background.get_or_prepare_reply(other, transaction=watch.transaction) == "It's back."
    )


@pytest.mark.parametrize("rejected", [False, True])
async def test_cancellation_during_release_preserves_the_original_failure(rejected: bool) -> None:
    watch = Watch()
    releasing, commit = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def delayed() -> AsyncIterator[background.ReplyState | None]:
        async with watch.transaction() as state:
            yield state
            if state is not None and state.claim is None:
                releasing.set()
                await commit.wait()

    agent, _, started, _ = supervisor()
    if rejected:
        agent = Agent(
            name="Assistant", model=ScriptedModel([[assistant_message("Skipped the read.")]])
        )
    task = asyncio.create_task(background.get_or_prepare_reply(agent, transaction=delayed))
    if not rejected:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
    await asyncio.wait_for(releasing.wait(), 2)
    task.cancel()
    commit.set()
    with pytest.raises(OutputGuardrailTripwireTriggered if rejected else asyncio.CancelledError):
        await task
    assert watch.state.claim is None and watch.state.reply is None


async def test_unchecked_text_is_never_saved() -> None:
    watch = Watch()
    agent = Agent(name="Assistant", model=ScriptedModel([[assistant_message("Skipped the read.")]]))
    with pytest.raises(OutputGuardrailTripwireTriggered):
        await background.get_or_prepare_reply(agent, transaction=watch.transaction)
    assert watch.state.reply is None and watch.state.claim is None


async def test_failed_release_preserves_the_original_error() -> None:
    watch = Watch()
    agent = Agent(name="Assistant", model=ScriptedModel([[assistant_message("Skipped the read.")]]))

    @asynccontextmanager
    async def unavailable_after_claim() -> AsyncIterator[background.ReplyState | None]:
        if watch.state.claim:
            raise OSError("Offline.")
        async with watch.transaction() as state:
            yield state

    with pytest.raises(OutputGuardrailTripwireTriggered):
        await background.get_or_prepare_reply(agent, transaction=unavailable_after_claim)
    assert watch.state.reply is None


@pytest.mark.parametrize("committed", [False, True])
async def test_uncertain_save_propagates_and_can_be_retried(committed: bool) -> None:
    watch = Watch()

    @asynccontextmanager
    async def unreliable() -> AsyncIterator[background.ReplyState | None]:
        async with watch.transaction() as state:
            yield state
            saving = state is not None and state.reply is not None
            if saving and not committed:
                raise OSError("Write rolled back.")
        if saving:
            raise OSError("Lost acknowledgment.")

    agent, _, _, finish = supervisor()
    finish.set()
    with pytest.raises(OSError):
        await background.get_or_prepare_reply(agent, transaction=unreliable)
    watch.state.now += 120
    retry, model, _, save = supervisor("Back again.")
    save.set()
    text = await background.get_or_prepare_reply(retry, transaction=watch.transaction)
    assert text == watch.state.reply == ("It's back." if committed else "Back again.")
    assert len(model.calls) == (0 if committed else 2)


@pytest.mark.parametrize("seconds", [0, -1, True, 1e-40, float("inf"), float("nan")])
async def test_invalid_claim_duration_never_starts_preparation(seconds: float) -> None:
    watch = Watch()
    agent, model, _, _ = supervisor()
    with pytest.raises(UserError, match="lease_seconds"):
        await background.get_or_prepare_reply(
            agent, transaction=watch.transaction, lease_seconds=seconds
        )
    assert not model.calls and watch.state.claim is None
