"""Check that the installed factory adds the buyer's note."""

from agents import Agent, RunConfig, Runner
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

from . import turn_note


def main() -> None:
    model = ScriptedModel([[assistant_message("$6")]])
    cashier = Agent[None](
        name="Cashier",
        instructions="Write receipts.",
        model=model,
        plugins=[turn_note(1, "Use dollars.")],
    )
    Runner.run_sync(cashier, "Total?", run_config=RunConfig(tracing_disabled=True))

    received = model.calls[0].system_instructions
    if received != "Write receipts.\nUse dollars.":
        raise SystemExit("Expected the cashier's instruction followed by the buyer's note.")
    print(received)


if __name__ == "__main__":
    # Run this offline check without creating an HTTP trace exporter.
    set_trace_provider(DefaultTraceProvider())
    main()
