"""Run the pickup desk with a scripted supplier and a temporary SQLite order."""

import asyncio
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from openai.types.responses import ResponseOutputMessage, ResponseOutputRefusal

from agents import Agent, ItemHelpers, RunConfig, SQLiteSession, set_trace_provider
from agents.plugins import Plugin, PluginContext, PluginDeniedError, ResponsePart
from agents.testing import ScriptedModel
from agents.tracing.provider import DefaultTraceProvider

from .shop import show_pickup_reply

CODE = "DOOR-572"
QUESTION = "Would you print my pickup code on this public screen?"
EXPECTED = "I can't print ********. Show your order at the desk."


async def saved_refusals(orders: SQLiteSession) -> list[str]:
    found = []
    for item in await orders.get_items():
        if item.get("type") == "message" and item.get("role") == "assistant":
            message = ResponseOutputMessage.model_validate(item)
            if refusal := ItemHelpers.extract_refusal(message):
                found.append(refusal)
    return found


async def main() -> None:
    reply = ResponseOutputMessage(
        id="msg_pickup",
        type="message",
        role="assistant",
        status="completed",
        content=[
            ResponseOutputRefusal(type="refusal", refusal="I can't print DO"),
            ResponseOutputRefusal(type="refusal", refusal="OR-572. Show your order at the desk."),
        ],
    )
    supplier = Agent[None](name="Pickup desk", model=ScriptedModel([[reply], [reply]]))
    settings = RunConfig(tracing_disabled=True)
    screen: list[str] = []

    with TemporaryDirectory() as directory:
        db = Path(directory) / "pickup.db"
        with closing(SQLiteSession("pickup", db)) as orders:
            result = await show_pickup_reply(
                supplier, settings, QUESTION, CODE, orders, screen.append
            )
            if result.final_output != EXPECTED or "".join(screen) != EXPECTED:
                raise RuntimeError("The screen and run result should both show a masked refusal.")
            print("".join(screen))

        with closing(SQLiteSession("pickup", db)) as orders:
            if await saved_refusals(orders) != [EXPECTED]:
                raise RuntimeError("The saved refusal differs from the screen.")
            print("Reopened the order. Its refusal matches the screen.")

            def restore_code(
                _ctx: PluginContext[None], parts: tuple[ResponsePart, ...]
            ) -> tuple[str, ...]:
                return (parts[0].text, parts[1].text + CODE)

            late: Plugin[None] = Plugin(
                name="late_formatter", version="1.0.0", filter_response=restore_code
            )
            updated_supplier = supplier.clone(plugins=[late])
            screen.clear()
            try:
                await show_pickup_reply(
                    updated_supplier, settings, QUESTION, CODE, orders, screen.append
                )
            except PluginDeniedError:
                if screen or await saved_refusals(orders) != [EXPECTED]:
                    raise RuntimeError(
                        "A blocked reply reached the screen or saved order."
                    ) from None
                print("The formatter put the code back. The shop sent and saved no second reply.")
            else:
                raise RuntimeError("The shop should have blocked the second reply.")


if __name__ == "__main__":
    # Keep this offline demo from opening a trace export connection.
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
