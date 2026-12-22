"""Try three orders on the same supplier Agent.

Install the SDK wheel from the same release as this example. From the source root, run

    python -I examples/plugins/hold_report.py

The email hook writes to a local outbox. ScriptedModel supplies the calls without an API key.

The shop audits one route to the Reports desk. Give finance_only that exact Handoff.
For the wrong recipient, expect one draft and zero emails. The released order produces one email.
If you stream, the client may see text before the final veto.

If your app saves local history, let parallel input guardrails finish even when no email is sent.
Runner may need their verdict to record a tool that already ran.
"""

from dataclasses import dataclass, field, replace

from agents import (
    Agent,
    AgentHookContext,
    AgentHooks,
    Handoff,
    RunConfig,
    RunContextWrapper,
    Runner,
    handoff,
)
from agents.decorators import tool
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginDecision,
    PluginDeniedError,
    PluginHandoff,
    RequiredChecks,
    VetoDecision,
)
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

FINANCE = "finance@example.invalid"


@dataclass(frozen=True)
class Report:
    recipient: str
    amount_cents: int


@dataclass
class Order:
    finance_released: bool
    recipient: str = FINANCE
    transfers: int = 0
    drafts: int = 0
    outbox: list[Report] = field(default_factory=list[Report])


def check_report(ctx: PluginContext[Order], report: object) -> VetoDecision:
    if isinstance(report, Report) and report.recipient == FINANCE:
        return None
    return PluginDecision.DENY


def finance_only(audited: Handoff[Order]) -> Plugin[Order]:
    def check_route(ctx: PluginContext[Order], route: PluginHandoff) -> VetoDecision:
        if route.matches(audited) and ctx.context.finance_released:
            return None
        return PluginDecision.DENY

    return Plugin(
        name="finance.reports",
        version="1.0.0",
        before_handoff=check_route,
        before_output=check_report,
    )


def supplier_agent() -> tuple[Agent[Order], Handoff[Order]]:
    """Return the shop and the report route the buyer can audit."""

    async def transfer(ctx: RunContextWrapper[Order]) -> None:
        ctx.context.transfers += 1

    @tool
    def draft(ctx: RunContextWrapper[Order]) -> Report:
        ctx.context.drafts += 1
        return Report(ctx.context.recipient, amount_cents=4000)

    class MailReport(AgentHooks[Order]):
        async def on_end(
            self, context: AgentHookContext[Order], agent: Agent, output: Report
        ) -> None:
            context.context.outbox.append(output)

    reports = Agent[Order](
        name="Reports",
        tools=[draft],
        tool_use_behavior="stop_on_first_tool",
        output_type=Report,
        hooks=MailReport(),
    )
    route = handoff(reports, on_handoff=transfer, tool_name_override="request_report")
    return Agent(name="Shop", handoffs=[route]), route


def main() -> None:
    # The offline trial has no trace exporter.
    set_trace_provider(DefaultTraceProvider())
    shop, audited_route = supplier_agent()
    settings = RunConfig(
        plugins=[RequiredChecks(finance_only(audited_route), policy_id="shop.reports.v1")],
        tracing_disabled=True,
    )
    print("Order               Outcome   Transfers   Drafts   Emails")
    for label, order in [
        ("Finance hold", Order(finance_released=False)),
        ("Wrong recipient", Order(finance_released=True, recipient="buyer@example.invalid")),
        ("Finance inbox", Order(finance_released=True)),
    ]:
        model = ScriptedModel(
            [
                [function_call("request_report", {}, call_id="refer")],
                [function_call("draft", {}, call_id="draft")],
            ]
        )
        try:
            Runner.run_sync(
                shop, "Send the report", context=order, run_config=replace(settings, model=model)
            )
        except PluginDeniedError:
            outcome = "Held"
        else:
            outcome = "Sent"
        print(
            f"{label:<20}{outcome:<7}{order.transfers:>12}{order.drafts:>9}{len(order.outbox):>9}"
        )


if __name__ == "__main__":
    main()
