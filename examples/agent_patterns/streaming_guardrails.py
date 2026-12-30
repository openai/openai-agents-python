from __future__ import annotations

import asyncio
from contextlib import suppress

from openai.types.responses import ResponseTextDeltaEvent
from pydantic import BaseModel, Field

from agents import Agent, Runner

"""
This example checks the accumulated response after every 300 or more new characters. The consumer pauses for each check while the producer can continue generating. A failed check stops the run. Text already printed remains visible.
"""


agent = Agent(
    name="Assistant",
    instructions=(
        "You are a helpful assistant. You ALWAYS write long responses, making sure to be verbose "
        "and detailed."
    ),
)


class GuardrailOutput(BaseModel):
    reasoning: str = Field(
        description="Reasoning about whether the response could be understood by a ten year old."
    )
    is_readable_by_ten_year_old: bool = Field(
        description="Whether the response is understandable by a ten year old."
    )


guardrail_agent = Agent(
    name="Checker",
    instructions=(
        "You will be given a question and a response. Your goal is to judge whether the response "
        "is simple enough to be understood by a ten year old."
    ),
    output_type=GuardrailOutput,
    model="gpt-6.2-sol",
)


async def check_guardrail(text: str) -> GuardrailOutput:
    result = await Runner.run(guardrail_agent, text)
    return result.final_output_as(GuardrailOutput)


async def main():
    question = "What is a black hole, and how does it behave?"
    result = Runner.run_streamed(agent, question)
    current_text = ""

    checked_length = 0
    events = result.stream_events()

    async def stop_stream() -> None:
        result.cancel()
        await events.aclose()
        async for _ in result.stream_events():
            pass

    try:
        async for event in events:
            if event.type != "raw_response_event" or not isinstance(
                event.data, ResponseTextDeltaEvent
            ):
                continue
            print(event.data.delta, end="", flush=True)
            current_text += event.data.delta
            if len(current_text) - checked_length >= 300:
                # Pause consumption while checking so only one check is in flight.
                print("\nRunning guardrail check")
                verdict = await check_guardrail(current_text)
                if not verdict.is_readable_by_ten_year_old:
                    print(f"\nGuardrail triggered. Reasoning:\n{verdict.reasoning}")
                    break
                checked_length = len(current_text)
        else:
            # Check any text that arrived after the last successful check.
            if len(current_text) > checked_length:
                verdict = await check_guardrail(current_text)
                if not verdict.is_readable_by_ten_year_old:
                    print(f"\nGuardrail triggered. Reasoning:\n{verdict.reasoning}")
            return
    except BaseException:
        # A producer failure during cleanup must not replace the checker's error or cancellation.
        with suppress(Exception):
            await stop_stream()
        raise

    await stop_stream()


if __name__ == "__main__":
    asyncio.run(main())
