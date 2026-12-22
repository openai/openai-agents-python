"""Check the instruction a receipt writer receives with and without this plugin."""

from agents import Agent, Runner
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

from . import amount_first


def main() -> None:
    model = ScriptedModel([[assistant_message("Receipt ready.")] for _ in range(2)])
    cashier = Agent[None](name="Cashier", model=model, plugins=[amount_first])
    prompt = "I paid $6 for two items. Write a receipt."
    Runner.run_sync(cashier, prompt)
    Runner.run_sync(cashier.clone(plugins=[]), prompt)

    with_plugin, without = (call.system_instructions for call in model.calls)
    if with_plugin != "Put the amount first." or without is not None:
        raise SystemExit(
            f"Check what the model received. With plugin {with_plugin!r}. Without {without!r}."
        )
    print(with_plugin)


if __name__ == "__main__":
    # Run this offline check without creating an HTTP trace exporter.
    set_trace_provider(DefaultTraceProvider())
    main()
