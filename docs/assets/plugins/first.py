from agents import Agent, Runner
from agents.plugins import ModelPatch, Plugin
from agents.testing import ScriptedModel, assistant_message


def amount_first(ctx, request):
    return ModelPatch(append_instructions="Put the amount first.")


style = Plugin(name="shop.amount_first", version="1.0.0", before_model=amount_first)
model = ScriptedModel([[assistant_message("Receipt ready.")]])
checkout = Agent(
    plugins=[style],  # Omit this line to remove the formatter.
    name="Checkout",
    instructions="Write a receipt.",
    model=model,
)

if __name__ == "__main__":
    from agents.tracing import set_trace_provider
    from agents.tracing.provider import DefaultTraceProvider

    # Keep this standalone example from starting an HTTP trace exporter.
    set_trace_provider(DefaultTraceProvider())
    Runner.run_sync(checkout, "I paid $18.50.")
    print(model.calls[0].system_instructions)
