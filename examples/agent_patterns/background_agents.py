"""Answer an upgrade question while a separate agent checks a bill.

Run `uv run python examples/agent_patterns/background_agents.py` without an API key.
Both agents use scripted responses. The app owns one read-only task for this chat.
"""

import asyncio
from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from agents import Agent, RunConfig, Runner, RunResult, TResponseInputItem
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message

UPGRADE_REPLY = "Yes, you can upgrade your phone."


class Reply(BaseModel):
    text: str
    check_bill: bool


async def chat(
    billing: Agent, play: Callable[[str], Awaitable[None]], billing_done: asyncio.Event
) -> None:
    """Play each reply to completion before starting the next one."""
    config = RunConfig(tracing_disabled=True)
    script = [
        Reply(text="I'm checking your bill.", check_bill=True),
        Reply(text=UPGRADE_REPLY, check_bill=False),
    ]
    supervisor = Agent(
        name="Assistant",
        output_type=Reply,
        model=ScriptedModel([[assistant_message(r.model_dump_json())] for r in script]),
    )
    pending: asyncio.Task[RunResult] | None = None
    history: list[TResponseInputItem] = []
    try:
        for question in ("Why did my bill go up?", "Can I upgrade my phone?"):
            print(f"Customer: {question}")
            history.append({"role": "user", "content": question})
            run = Runner.run_streamed(supervisor, history, run_config=config)
            async for _ in run.stream_events():
                pass
            history = run.to_input_list()
            reply: Reply = run.final_output

            # Only the chat loop starts work, after the supervisor's turn has finished.
            if reply.check_bill and pending is None:
                pending = asyncio.create_task(
                    Runner.run(billing, "Explain the change in my bill.", run_config=config)
                )
                pending.add_done_callback(lambda _: billing_done.set())
            await play(reply.text)

        # The customer doesn't need to ask for the result.
        if pending is not None:
            # Keep chat cancellation separate even if billing handles it and returns a result.
            result = await asyncio.shield(pending)
            await play(result.final_output)
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def main() -> None:
    # Simulate billing finishing during playback without relying on a timer.
    playing_upgrade = asyncio.Event()
    billing_done = asyncio.Event()

    async def compare_bills(_call: ModelCall) -> ModelStep:
        await playing_upgrade.wait()
        return ModelStep(
            output=[assistant_message("A $12 roaming charge raised your bill from $80 to $92.")]
        )

    async def play(text: str) -> None:
        print(f"Assistant: {text}")
        if text == UPGRADE_REPLY:
            playing_upgrade.set()
            await billing_done.wait()
            print("[Billing run finished]")
            print("[Upgrade playback finished]")

    billing = Agent(name="Billing", model=ScriptedModel([ModelStep.respond(compare_bills)]))
    await chat(billing, play, billing_done)


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=10))
