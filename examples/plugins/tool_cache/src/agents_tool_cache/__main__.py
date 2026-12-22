"""Run the buyer's three catalog visits with python -m agents_tool_cache."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from typing import ClassVar

from pydantic import BaseModel, field_validator

from agents import Agent, FunctionTool, RunConfig, Runner
from agents.decorators import tool, tool_input_guardrail
from agents.plugins import Plugin, PluginContext, ToolGrant, ToolInvocation, ToolNext
from agents.testing import ScriptedModel, function_call
from agents.tool_context import ToolContext
from agents.tool_guardrails import ToolGuardrailFunctionOutput, ToolInputGuardrailData
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

from . import ReadScope, cache_reads


@dataclass(frozen=True)
class Visit:
    tenant: str
    can_read_catalog: bool
    pickup_window: str


class Listing(BaseModel):
    title: str
    pickup: str
    warehouse_bin: str | None
    pickup_checks: ClassVar[int] = 0

    @field_validator("pickup")
    @classmethod
    def check_pickup(cls, window: str) -> str:
        cls.pickup_checks += 1
        if not window.strip():
            raise ValueError("Give the customer a pickup time.")
        return window


def supplier_catalog(reads: Counter[str], audits: list[str]) -> tuple[Agent[Visit], FunctionTool]:
    catalog = {
        "Harbor": {"mug": "Sea blue mug"},
        "Hill": {"mug": "Moss green mug"},
    }

    @tool_input_guardrail
    def check_access(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
        if data.context.context.can_read_catalog:
            return ToolGuardrailFunctionOutput.allow()
        return ToolGuardrailFunctionOutput.reject_content("Catalog access required.")

    @tool(output_type=Listing, tool_input_guardrails=[check_access])
    def lookup(ctx: ToolContext[Visit], sku: str) -> dict[str, object]:
        tenant = ctx.context.tenant
        reads[tenant] += 1
        return {
            "title": catalog[tenant][sku],
            "pickup": "Ask at the desk",
            "warehouse_bin": "C7",
        }

    invoke = lookup.on_invoke_tool

    async def scrub(ctx: ToolContext[Visit], arguments: str) -> Listing:
        listing = await invoke(ctx, arguments)
        assert isinstance(listing, Listing)
        audits.append(ctx.context.tenant)
        return listing.model_copy(update={"warehouse_bin": None})

    lookup.on_invoke_tool = scrub
    return Agent(name="Catalog", tools=[lookup], tool_use_behavior="stop_on_first_tool"), lookup


async def add_pickup_window(
    ctx: PluginContext[Visit], call: ToolInvocation, next_: ToolNext
) -> object:
    listing = await next_()
    assert isinstance(listing, dict)
    return {**listing, "pickup": ctx.context.pickup_window}


def readers(ctx: PluginContext[Visit], call: ToolInvocation) -> ReadScope:
    return ReadScope(tenant=ctx.context.tenant, permission="catalog-read")


def main() -> None:
    # The offline catalog needs no HTTP trace exporter.
    set_trace_provider(DefaultTraceProvider())
    reads: Counter[str] = Counter()
    audits: list[str] = []
    catalog, lookup = supplier_catalog(reads, audits)
    audited_callback = lookup.on_invoke_tool

    cache = cache_reads(readers)
    schedule = Plugin(name="pickup.today", version="1.0.0", around_call=add_pickup_window)
    config = RunConfig(
        plugins=[cache, schedule],
        plugin_tool_grants=[ToolGrant(cache, lookup), ToolGrant(schedule, lookup)],
        tracing_disabled=True,
    )

    def shop(settings: RunConfig, tenant: str, window: str, expected_title: str) -> None:
        previous_checks = Listing.pickup_checks
        model = ScriptedModel([[function_call("lookup", {"sku": "mug"}, call_id="pickup")]])
        result = Runner.run_sync(
            catalog,
            "Can I pick up the mug?",
            context=Visit(tenant, can_read_catalog=True, pickup_window=window),
            run_config=replace(settings, model=model),
        )
        (listing,) = (
            item.output for item in result.new_items if item.type == "tool_call_output_item"
        )
        assert isinstance(listing, Listing)
        assert (listing.title, listing.pickup) == (expected_title, window)
        assert Listing.pickup_checks == previous_checks + 1 and listing.warehouse_bin is None
        print(
            f"{tenant} | {listing.title} | pickup {listing.pickup} | {reads[tenant]} backend read"
        )

    shop(config, "Harbor", "9 to 11", "Sea blue mug")
    replanned = replace(config, plugins=[schedule, cache])
    shop(replanned, "Harbor", "2 to 4", "Sea blue mug")
    shop(replanned, "Hill", "4 to 6", "Moss green mug")

    assert reads == {"Harbor": 1, "Hill": 1}
    assert audits == ["Harbor", "Harbor", "Hill"]
    assert lookup.on_invoke_tool is audited_callback
    print(f"The supplier logged all {len(audits)} visits and hid the warehouse bin.")
    print("It validated the pickup time once per visit.")


if __name__ == "__main__":
    main()
