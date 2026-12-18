"""Release of Runner-owned resources when retrying a failed deposit."""

from __future__ import annotations

import asyncio
import io
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from openai.types.responses import ResponseCustomToolCall, ResponseTextDeltaEvent

from agents import (
    Agent,
    ComputerProvider,
    ComputerTool,
    CustomTool,
    FunctionTool,
    GuardrailFunctionOutput,
    ModelBehaviorError,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunHooks,
    Runner,
    RunState,
    Tool,
    ToolsToFinalOutputResult,
    UserError,
)
from agents.decorators import output_guardrail, tool
from agents.run_internal.run_cancellation import _run_with_cancellation
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Capability
from agents.sandbox.capabilities.tools.apply_patch_tool import SandboxApplyPatchTool
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call
from tests.test_computer_tool_lifecycle import FakeComputer
from tests.test_run_state_pending_input import _make_after_turn_state
from tests.utils.run_cancellation import assert_requires_live_state, assert_still_waiting
from tests.utils.simple_session import SimpleListSession

from ._runtime_fakes import _BlockingClient, _FakeClient, _FakeSession, _sandbox_run_config

pytestmark = pytest.mark.asyncio


async def test_cancelled_second_write_cannot_repeat_the_first_edit_after_restore() -> None:
    files = {"ledger": b"Reservations\n", "post": b"Outbox\n"}
    writes: list[str] = []

    # Only the provider can cancel its own acknowledgement midway through the same patch.
    class Disk(_FakeSession):
        async def read(self, path: Path, *, user: object = None) -> io.BytesIO:
            return io.BytesIO(files[path.name])

        async def mkdir(self, path: Path | str, **kwargs: Any) -> None:
            pass

        async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
            writes.append(path.name)
            if writes == ["ledger", "post"]:
                ack: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                ack.cancel()
                await ack
            files[path.name] = data.read()

    def edit(call_id: str) -> ResponseCustomToolCall:
        return ResponseCustomToolCall(
            type="custom_tool_call",
            name="apply_patch",
            call_id=call_id,
            input=(
                "*** Begin Patch\n*** Update File: ledger\n@@\n Reservations\n+Window seat\n"
                "*** Update File: post\n@@\n Outbox\n+Receipt\n*** End Patch"
            ),
        )

    model, agent, state, _ = await _make_after_turn_state()
    agent.tools.append(SandboxApplyPatchTool(session=Disk(Manifest())))
    model.extend([[edit("first")], [edit("retry")], [assistant_message("Done")]])
    with pytest.raises(asyncio.CancelledError):
        await _run_with_cancellation(lambda: Runner.run(agent, state))
    assert writes == ["ledger", "post"]
    restored = await RunState.from_string(agent, state.to_string())
    calls = len(model.calls)
    with pytest.raises(UserError, match="unrecoverable"):
        await Runner.run(agent, restored)
    assert len(model.calls) == calls
    assert files == {"ledger": b"Reservations\nWindow seat\n", "post": b"Outbox\n"}
    assert writes == ["ledger", "post"]


def _workspace() -> RunConfig:
    return _sandbox_run_config(_FakeClient(_FakeSession(Manifest())))


async def test_a_session_bound_tool_cannot_lose_its_block_on_restore() -> None:
    charges: list[str] = []

    class Store(Capability):
        def tools(self) -> list[Tool]:
            async def pay(*args: Any) -> str:
                charges.append("paid")
                raise asyncio.CancelledError

            return [CustomTool("pay", "Pay.", pay, needs_approval=True)]

    request = ResponseCustomToolCall(
        type="custom_tool_call", call_id="charge", name="pay", input="25"
    )
    model = ScriptedModel([[request]])
    agent = SandboxAgent(name="shop", model=model, capabilities=[Store(type="store")])
    pending = await Runner.run(agent, "Buy a ticket", run_config=_workspace())
    state = pending.to_state()
    state.approve(pending.interruptions[0])

    with pytest.raises(asyncio.CancelledError):
        await _run_with_cancellation(lambda: Runner.run(agent, state, run_config=_workspace()))
    # A new sandbox supplies pay only after the checkpoint reader has resolved actions.
    assert_requires_live_state(state)
    with pytest.raises(ModelBehaviorError, match="output was not committed"):
        await Runner.run(agent, state, run_config=_workspace())
    assert charges == ["paid"]
    assert len(model.calls) == 1


async def _reservation(
    confirm: FunctionTool,
    arguments: dict[str, Any],
    workspace: Callable[[], RunConfig] = _workspace,
) -> tuple[SandboxAgent[None], RunState, list[int]]:
    """Pay the deposit, fail to print its receipt, then approve the remaining work."""
    payments: list[int] = []

    @tool(needs_approval=True)
    def deposit() -> str:
        payments.append(25)
        return "paid"

    class ReceiptPrinter(RunHooks[None]):
        async def on_tool_end(self, *args: Any) -> None:
            raise UserError("Receipt printer offline")

    charge = function_call("deposit", {}, call_id="deposit")
    book = function_call(confirm.name, arguments, call_id="confirmation")
    hotel: SandboxAgent[None] = SandboxAgent(
        name="Hotel",
        model=ScriptedModel([[charge, book]]),
        tools=[deposit, confirm],
        tool_use_behavior="stop_on_first_tool",
    )
    pending = await Runner.run(hotel, "Book a room", run_config=workspace())
    state = pending.to_state()
    state.approve(next(q for q in pending.interruptions if q.tool_name == "deposit"))

    with pytest.raises(UserError, match="Receipt printer offline"):
        await _run_with_cancellation(
            lambda: Runner.run(hotel, state, hooks=ReceiptPrinter(), run_config=workspace())
        )
    assert payments == [25]
    assert_requires_live_state(state)
    state.approve(next(q for q in state.get_interruptions() if q.tool_name == confirm.name))
    return hotel, state, payments


@pytest.mark.parametrize("caller", ["ordinary", "stream consumer", "explicit opt-in"])
@pytest.mark.parametrize("streamed_tool", [False, True])
async def test_retry_waits_for_both_workspaces_with_the_callers_save_policy(
    caller: str, streamed_tool: bool
) -> None:
    entered, finish = asyncio.Event(), asyncio.Event()

    async def book(*args: Any) -> list[Any]:
        entered.set()
        await finish.wait()
        return [assistant_message("Confirmed")]

    child, parent = (_BlockingClient(_FakeSession(Manifest())) for _ in range(2))
    desk: SandboxAgent[None] = SandboxAgent(
        name="desk", model=ScriptedModel([ModelStep.respond(book)])
    )
    confirm = desk.as_tool(
        "book",
        "Book.",
        needs_approval=True,
        run_config=_sandbox_run_config(child),
        on_stream=(lambda event: None) if streamed_tool else None,
    )
    hotel, retry, payments = await _reservation(confirm, {"input": "One room"})
    assert child.create_kwargs is None

    config = _sandbox_run_config(parent)
    stream = (
        Runner.run_streamed(hotel, retry, run_config=config)
        if caller == "stream consumer"
        else None
    )

    async def consume() -> None:
        if stream is not None:
            async for _ in stream.stream_events():
                pass
        elif caller == "explicit opt-in":
            await _run_with_cancellation(lambda: Runner.run(hotel, retry, run_config=config))
        else:
            await Runner.run(hotel, retry, run_config=config)

    trip = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        trip.cancel()

        for client in (child, parent):
            await asyncio.wait_for(client.deleting.wait(), 3)
            trip.cancel()
            await assert_still_waiting(trip)
            if client is child:
                assert not parent.deleting.is_set()
            else:
                assert child.deleted
            client.release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(trip), 3)
        assert payments == [25]
        for client in (child, parent):
            assert client.delete_calls == 1
            assert client.inner_session.stop_calls == (0 if caller == "explicit opt-in" else 1)
    finally:
        finish.set()
        child.release.set()
        parent.release.set()
        await asyncio.wait_for(asyncio.gather(trip, return_exceptions=True), 3)
        if stream is not None and stream.run_loop_task is not None:
            await asyncio.wait_for(asyncio.gather(stream.run_loop_task, return_exceptions=True), 3)


@tool(needs_approval=True)
def assign_room() -> str:
    return "Room 6"


async def test_cancelled_decision_cannot_start_new_work_or_abandon_the_workspace() -> None:
    async def check_availability(ctx: Any, results: Any) -> ToolsToFinalOutputResult:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return ToolsToFinalOutputResult(is_final_output=False)

    hotel, retry, payments = await _reservation(assign_room, {})
    hotel.tool_use_behavior = check_availability
    model = ScriptedModel([[assistant_message("Would you like a second room?")]])
    hotel.model = model
    client = _BlockingClient(_FakeSession(Manifest()))

    lookup = asyncio.create_task(Runner.run(hotel, retry, run_config=_sandbox_run_config(client)))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        lookup.cancel()
        await assert_still_waiting(lookup)
    finally:
        client.release.set()
        await asyncio.wait_for(asyncio.gather(lookup, return_exceptions=True), 3)

    assert lookup.cancelled()
    assert client.delete_calls == 1
    assert payments == [25]
    assert not model.calls


@pytest.mark.skipif(sys.platform == "win32", reason="The filesystem test session requires Unix.")
@pytest.mark.parametrize("cancelled_write", [False, True], ids=["disk error", "cancelled write"])
async def test_reader_gets_the_outcome_when_the_memory_writer_stops(
    cancelled_write: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    # Use a real rollout write and a provider that can suspend during deletion.
    from ._filesystem_test_session import FilesystemTestSandboxSession
    from .test_memory import _DeleteTrackingFilesystemTestSandboxClient, _memory_config

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    ready = asyncio.Event()
    attempted = False

    class Session(FilesystemTestSandboxSession):
        async def write(self, path: Path, *args: Any, **kwargs: Any) -> None:
            nonlocal attempted
            if path.suffix == ".jsonl":
                attempted = True
                await ready.wait()
                stream.cancel()
                if cancelled_write:
                    raise asyncio.CancelledError("Backup cancelled")
                raise OSError("Disk unavailable")
            await super().write(path, *args, **kwargs)

    class Disk(_DeleteTrackingFilesystemTestSandboxClient):
        session_class = Session

        async def delete(self, session: SandboxSession) -> SandboxSession:
            await asyncio.sleep(0)
            return await super().delete(session)

    def workspace() -> RunConfig:
        return RunConfig(sandbox=SandboxRunConfig(client=Disk()))

    @output_guardrail
    async def reject(*args: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    hotel, retry, payments = await _reservation(assign_room, {}, workspace)
    hotel.output_guardrails = [reject]
    hotel.capabilities = [_memory_config()]
    disk = Disk()
    stream = Runner.run_streamed(
        hotel, retry, run_config=RunConfig(sandbox=SandboxRunConfig(client=disk))
    )
    ready.set()

    # Ordinary streamed cleanup reports a local cancellation and logs a disk error.
    with pytest.raises(
        asyncio.CancelledError if cancelled_write else OutputGuardrailTripwireTriggered
    ):
        async for _ in stream.stream_events():
            pass

    assert stream.failure_stage == (None if cancelled_write else "output_guardrail")
    assert payments == [25] and attempted
    (directory,) = disk.deleted_roots
    assert not directory.exists()


@pytest.mark.parametrize("overflow", [False, True], ids=["subscriber", "overflow"])
async def test_a_stopped_stream_cannot_start_a_new_snapshot(overflow: bool) -> None:
    reporting, started, interrupted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = asyncio.Event()
    client = _BlockingClient(_FakeSession(Manifest()))

    async def model(call: ModelCall) -> AsyncIterator[ResponseTextDeltaEvent]:
        started.set()
        try:
            await reporting.wait()
            if overflow:
                # Fill the single pending slot while the subscriber handles the first event.
                for index in range(2):
                    yield ResponseTextDeltaEvent(
                        type="response.output_text.delta",
                        delta="a",
                        item_id="message",
                        output_index=0,
                        content_index=0,
                        sequence_number=index,
                        logprobs=[],
                    )
            await release.wait()
        finally:
            interrupted.set()

    async def report(event: Any) -> None:
        reporting.set()
        await started.wait()
        if overflow:
            await release.wait()
        raise asyncio.CancelledError

    desk = SandboxAgent(name="desk", model=ScriptedModel([ModelStep.stream(model)]))
    book = desk.as_tool(
        "book",
        "Book.",
        on_stream=report,
        on_stream_max_pending_events=1,
        run_config=_sandbox_run_config(client),
        failure_error_function=None,
    )
    hotel = Agent(
        name="hotel",
        tools=[book],
        model=ScriptedModel([[function_call("book", {"input": "go"}, call_id="b")]]),
    )
    task = asyncio.create_task(_run_with_cancellation(lambda: Runner.run(hotel, "go")))
    try:
        await asyncio.wait_for(client.deleting.wait(), 3)
        assert interrupted.is_set()
        await assert_still_waiting(task)
    finally:
        client.release.set()
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
    with pytest.raises(
        UserError if overflow else asyncio.CancelledError, match="backlog" if overflow else None
    ):
        await task
    assert client.inner_session.stop_calls == 0
    assert (
        client.deleted and client.delete_calls == client.inner_session.close_dependency_calls == 1
    )


@pytest.mark.parametrize("stage", ["model", "computer", "sandbox"])
@pytest.mark.parametrize("streamed", [False, True])
async def test_retry_cannot_record_a_failed_delegate_as_a_receipt(
    stage: str, streamed: bool
) -> None:
    closed: list[str] = []
    failure = UserError("Booking unavailable")

    # The first release cancels after the handoff destination has already failed.
    class DeskModel(ScriptedModel):
        async def _cleanup_on_run_end(self, owner: object) -> None:
            closed.append("desk" if self is entry else "booking")
            if stage == "model" and self is entry:
                raise asyncio.CancelledError

    class Workspace(_FakeSession):
        async def shutdown(self) -> None:
            await super().shutdown()
            if stage == "sandbox":
                raise asyncio.CancelledError

    async def dispose(*, run_context: Any, computer: FakeComputer) -> None:
        closed.append(computer.label)
        if stage == "computer" and computer.label == "first":
            raise asyncio.CancelledError

    def screen(label: str) -> ComputerTool:
        return ComputerTool(
            computer=ComputerProvider(create=lambda **kwargs: FakeComputer(label), dispose=dispose)
        )

    client = _FakeClient(Workspace(Manifest()))
    entry = DeskModel([[function_call("transfer_to_booking", {}, call_id="transfer")]])
    booking = SandboxAgent(name="booking", model=DeskModel([failure]), tools=[screen("second")])
    desk = Agent(name="desk", model=entry, tools=[screen("first")], handoffs=[booking])
    book = desk.as_tool(
        "book",
        "Book.",
        needs_approval=True,
        on_stream=(lambda event: None) if streamed else None,
        failure_error_function=None,
        run_config=_sandbox_run_config(client),
    )
    hotel, retry, payments = await _reservation(book, {"input": "go"})
    with pytest.raises(UserError) as exc:
        await Runner.run(hotel, retry, run_config=_workspace())
    assert exc.value is failure and failure.run_data is not None
    assert not [
        item
        for item in failure.run_data.new_items
        if item.type == "tool_call_output_item"
        and item.to_input_item().get("call_id") == "confirmation"
    ]
    assert closed == ["desk", "booking", "first", "second"]
    assert client.delete_calls == client.inner_session.close_dependency_calls == 1
    assert payments == [25]


@pytest.mark.parametrize("stage", ["history", "model"])
async def test_retry_cannot_publish_a_cancelled_stream_as_a_booking(stage: str) -> None:
    class CancelledRead(SimpleListSession):
        async def get_items(self, limit: int | None = None) -> list[Any]:
            raise asyncio.CancelledError("Reading booking history cancelled")

    async def cancel(call: ModelCall) -> ModelStep:
        raise asyncio.CancelledError("Booking cancelled")

    model = ScriptedModel([ModelStep.respond(cancel)])
    desk = Agent(name="desk", model=model)
    book = desk.as_tool(
        "book",
        "Book.",
        needs_approval=True,
        on_stream=lambda event: None,
        failure_error_function=None,
        session=CancelledRead() if stage == "history" else None,
    )
    hotel, retry, payments = await _reservation(book, {"input": "go"})
    with pytest.raises(asyncio.CancelledError):
        await Runner.run(hotel, retry, run_config=_workspace())
    assert payments == [25]
    assert len(model.calls) == int(stage == "model")


@pytest.mark.parametrize("when", ["booking", "shutdown"])
async def test_reader_cancellation_survives_cancelled_sandbox_shutdown(when: str) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(stage: str) -> None:
        if when == stage:
            started.set()
            await release.wait()

    @tool(needs_approval=True)
    async def book() -> None:
        await hold("booking")

    class Session(_FakeSession):
        async def shutdown(self) -> None:
            await super().shutdown()
            await hold("shutdown")
            raise asyncio.CancelledError("shutdown stopped")

    hotel, retry, payments = await _reservation(book, {})
    client = _FakeClient(Session(Manifest()))
    stream = Runner.run_streamed(hotel, retry, run_config=_sandbox_run_config(client))

    async def consume() -> None:
        # Check the reader's exception before another waiter can replace its cancellation message.
        with pytest.raises(asyncio.CancelledError, match="reader stopped"):
            async for _ in stream.stream_events():
                pass

    reader = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        reader.cancel("reader stopped")
        release.set()
        await asyncio.wait_for(reader, 3)
    assert payments == [25]
    assert client.inner_session.shutdown_calls == client.delete_calls == 1


async def test_withdrawn_stream_waits_for_its_model_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.models.multi_provider import MultiProvider

    closing: asyncio.Future[MultiProvider] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    aclose = MultiProvider.aclose
    closed: list[MultiProvider] = []

    async def close(provider: MultiProvider) -> None:
        if not closing.done():
            closing.set_result(provider)
        if provider is closing.result():
            # Suspend the actual provider close, including a close of an unused provider.
            await release.wait()
        await aclose(provider)
        closed.append(provider)

    hotel, retry, payments = await _reservation(assign_room, {})
    monkeypatch.setattr(MultiProvider, "aclose", close)
    sandbox = _workspace().sandbox
    stream = Runner.run_streamed(hotel, retry, run_config={"sandbox": sandbox})
    stream.cancel()
    ready = asyncio.Event()

    async def consume() -> None:
        ready.set()
        async for _ in stream.stream_events():
            pass

    reader = asyncio.create_task(consume())
    try:
        held = await asyncio.wait_for(asyncio.shield(closing), 3)
        await asyncio.wait_for(ready.wait(), 3)
        reader.cancel()
        await assert_still_waiting(reader)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), 3)

    assert reader.cancelled()
    assert payments == [25] and closed.count(held) == 1
