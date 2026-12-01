"""Block a handoff when a source tool returns a ticket that needs human review."""

import asyncio

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    RunConfig,
    RunContextWrapper,
    Runner,
    TResponseInputItem,
)
from agents.decorators import input_guardrail, tool
from agents.testing import ScriptedModel, function_call


@tool
def read_ticket() -> str:
    return "needs human review"


@input_guardrail
async def check_ticket(
    ctx: RunContextWrapper[None], agent: Agent[None], value: str | list[TResponseInputItem]
) -> GuardrailFunctionOutput:
    # A real application would apply its own policy to the forwarded items.
    blocked = isinstance(value, list) and any(
        item.get("type") == "function_call_output" and item.get("output") == "needs human review"
        for item in value
    )
    return GuardrailFunctionOutput(output_info=None, tripwire_triggered=blocked)


async def main() -> None:
    # Scripted models make this example runnable without an API key.
    specialist = Agent(name="Specialist", input_guardrails=[check_ticket], model=ScriptedModel())
    triage = Agent(
        name="Triage",
        tools=[read_ticket],
        handoffs=[specialist],
        model=ScriptedModel(
            [
                [function_call("read_ticket", {}, call_id="read")],
                [function_call("transfer_to_specialist", {}, call_id="transfer")],
            ]
        ),
    )
    try:
        await Runner.run(
            triage,
            "Handle this ticket",
            run_config=RunConfig(run_handoff_input_guardrails=True, tracing_disabled=True),
        )
    except InputGuardrailTripwireTriggered:
        print("The ticket needs human review. The specialist's model has not run.")


if __name__ == "__main__":
    asyncio.run(main())
