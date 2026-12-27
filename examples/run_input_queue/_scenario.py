"""Drive the same public Runner scenario with each queue implementation."""

from __future__ import annotations

import asyncio
import sys
from uuid import uuid4

from agents import Agent, RunConfig, Runner
from agents.run_input_queue import InMemoryRunInputQueue, RemoteRunInputQueue
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message

ROOM = "Include Room 2."
TIME = "Start at 7 PM."


async def send(queue: RemoteRunInputQueue, action: str) -> None:
    if action == "add":
        await queue.add_input(ROOM, message_id=uuid4().hex)
    else:
        await queue.steer(TIME, message_id=uuid4().hex)


async def check_storage(queue: RemoteRunInputQueue, other: RemoteRunInputQueue) -> None:
    """Check conditional writes on fresh, isolated test keys before running the example."""
    assert not await queue.read_fields(["head"])
    values = (b"\x00first", b"\xffsecond")
    winners = await asyncio.gather(
        *(queue.commit(None, {"head": value}, notify=False) for value in values)
    )
    assert sum(winners) == 1
    current = values[winners.index(True)]
    assert await queue.read_fields(["head"]) == {"head": current}
    assert not await other.read_fields(["head"])
    assert await queue.commit(current, {"head": b"next"}, notify=False)
    assert not await queue.commit(current, {"head": b"stale"}, notify=False)
    assert await queue.read_fields(["head"]) == {"head": b"next"}


async def demo(
    queue: InMemoryRunInputQueue | RemoteRunInputQueue,
    streamed: bool,
    sender: tuple[str, ...] = (),
) -> None:
    prompt = "Announce the meeting."
    draft = "Meeting at 6 PM."
    print("\nRunner.run_streamed" if streamed else "\nRunner.run")

    def show(label: str, text: str) -> None:
        print(f"  {label:<12} {text}", flush=True)

    started = asyncio.Event()
    interrupted = asyncio.Event()

    async def submit(action: str) -> None:
        if isinstance(queue, InMemoryRunInputQueue):
            if action == "add":
                queue.add_input(ROOM)
            else:
                queue.steer(TIME)
            return
        child = await asyncio.create_subprocess_exec(sys.executable, "-m", *sender, action)
        try:
            if await child.wait():
                raise RuntimeError("Sender failed")
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()

    async def first(call: ModelCall) -> ModelStep:
        show("Request 1", prompt)
        show("add_input()", ROOM)
        await submit("add")
        return ModelStep(output=[assistant_message(draft, item_id="first")])

    async def second(call: ModelCall) -> ModelStep:
        assert call.input[-1] == {"role": "user", "content": ROOM}
        show("Draft", draft)
        show("Request 2", "Revising the draft with the room number...")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            interrupted.set()
        raise AssertionError("Expected a correction")

    answer = "Meeting at 7 PM in Room 2."
    model = ScriptedModel(
        [ModelStep.respond(first), ModelStep.respond(second), [assistant_message(answer)]]
    )
    agent = Agent(name="Editor", model=model)
    config = RunConfig(input_queue=queue, tracing_disabled=True)

    async def run() -> str:
        if not streamed:
            result = await Runner.run(agent, prompt, run_config=config)
            return str(result.final_output)
        stream = Runner.run_streamed(agent, prompt, run_config=config)
        async for _ in stream.stream_events():
            pass
        return str(stream.final_output)

    async def correct() -> None:
        await started.wait()
        show("steer()", TIME)
        await submit("steer")

    async def exercise() -> str:
        update = asyncio.create_task(correct())
        try:
            output = await run()
            await update
            return output
        finally:
            if not update.done():
                update.cancel()
            await asyncio.gather(update, return_exceptions=True)

    if isinstance(queue, RemoteRunInputQueue):
        if streamed:
            async with queue.consumer():
                output = await exercise()
        else:
            output = await exercise()
        status = await queue.inspect_recovery()
        assert not status.active and not status.pending and not status.applying
        async with queue.consumer():
            pass
    else:
        output = await exercise()
        assert queue.take_pending_input() == []
    assert output == answer and interrupted.is_set() and len(model.calls) == 3
    assert model.calls[-1].input[-2:] == [{"role": "user", "content": s} for s in (ROOM, TIME)]
    show("Request 2", "Interrupted by steer().")
    show("Request 3", f"{ROOM} {TIME}")
    show("Final", output)
