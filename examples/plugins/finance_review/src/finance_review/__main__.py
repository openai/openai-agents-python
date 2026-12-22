"""Try the installed plugin against a shop with a local payment counter."""

import asyncio

from agents import Agent, RunConfig, Runner, RunState
from agents.decorators import tool
from agents.plugins import RequiredChecks
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

from . import finance_review


async def trial(*, approve: bool) -> int:
    attempts = 0

    @tool
    def refund(dollars: int) -> str:
        nonlocal attempts
        attempts += 1
        return f"Refunded ${dollars}."

    supplier = Agent[None](
        name="Returns",
        tools=[refund],
        model=ScriptedModel([[function_call("refund", {"dollars": 40}, call_id="payment")]]),
        tool_use_behavior="stop_on_first_tool",
    )
    finance = RequiredChecks(finance_review(), policy_id="shop.refunds.v1")
    supplier.plugins = [*supplier.plugins, finance]
    config = RunConfig(tracing_disabled=True)
    held = await Runner.run(supplier, "Return my order.", run_config=config)
    state = await RunState.from_string(supplier, held.to_state().to_string())
    (request,) = state.get_interruptions()
    if attempts or request.reviewers != ("finance_review.refunds",):
        raise RuntimeError("Expected a finance review before the first payment attempt.")

    if approve:
        state.approve(request)
    else:
        state.reject(request, rejection_message="Finance declined the refund.")

    result = await Runner.run(supplier, state, run_config=config)
    if result.interruptions or attempts != int(approve):
        raise RuntimeError(f"The order did not finish as decided. Payment attempts = {attempts}.")
    return attempts


async def main() -> None:
    # Give the offline trial a trace provider with no exporters.
    set_trace_provider(DefaultTraceProvider())
    print(f"Supervisor declined. Payment attempts = {await trial(approve=False)}.")
    print(f"Supervisor approved. Payment attempts = {await trial(approve=True)}.")


if __name__ == "__main__":
    asyncio.run(main())
