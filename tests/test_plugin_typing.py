# pyright: reportArgumentType=true, reportUnnecessaryTypeIgnoreComment=true
# mypy: warn-unused-ignores
"""A publisher can type its plugin without importing its buyers' context classes."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import pytest
from typing_extensions import assert_type

from agents import Agent, Runner
from agents.plugins import (
    ModelPatch,
    Plugin,
    PluginContext,
    PluginDecision,
    PluginToolCall,
    RequiredChecks,
)
from agents.run_config import ModelInputData
from agents.testing import ScriptedModel, assistant_message


class _Sale(Protocol):
    @property
    def currency(self) -> str: ...


def _format(ctx: PluginContext[_Sale], request: ModelInputData) -> ModelPatch:
    return ModelPatch(append_instructions=f"Show prices in {ctx.context.currency}.")


_formatter = Plugin(name="display.currency", version="1", before_model=_format)


@dataclass
class _BookOrder:
    isbn: str
    currency: str


@dataclass
class _Ticket:
    currency: str
    row: int


@pytest.mark.asyncio
async def test_bookseller_and_theater_install_the_same_protocol_plugin() -> None:
    assert_type(_formatter, Plugin[_Sale])
    model = ScriptedModel([[assistant_message("£6")], [assistant_message("€11")]])
    books = Agent[_BookOrder](name="Books", plugins=[_formatter], model=model)
    theater = Agent[_Ticket](name="Box office", plugins=[_formatter], model=model)

    await Runner.run(books, "Price?", context=_BookOrder("9780702309515", "GBP"))
    await Runner.run(theater, "Price?", context=_Ticket("EUR", 7))
    assert [call.system_instructions for call in model.calls] == [
        "Show prices in GBP.",
        "Show prices in EUR.",
    ]


if TYPE_CHECKING:

    def _currency_check(ctx: PluginContext[_Sale], call: PluginToolCall) -> PluginDecision | None:
        return None if ctx.context.currency == "GBP" else PluginDecision.REVIEW

    finance = Plugin(name="finance", version="1", check_tool=_currency_check)
    required = RequiredChecks(finance, policy_id="shop.purchases")
    assert_type(required, RequiredChecks[_Sale])
    Agent[_BookOrder](name="Books", plugins=[_formatter, required])
    Agent[object](name="Market", plugins=[required])  # type: ignore[list-item]

    # A theater can reuse a callback that only needs the sale currency.
    Plugin[_Ticket](name="ticket.price", version="1", before_model=_format)

    def _seat(ctx: PluginContext[_Ticket], request: ModelInputData) -> ModelPatch:
        return ModelPatch(append_instructions=f"Print row {ctx.context.row} on the ticket.")

    seats = Plugin(name="ticket.row", version="1", before_model=_seat)

    # A shop accepting any sale cannot promise the plugin a seat row.
    Agent[_Sale](name="Market", plugins=[seats])  # type: ignore[list-item]
    Plugin[_Sale](name="market", version="1", before_model=_seat)  # type: ignore[arg-type]
