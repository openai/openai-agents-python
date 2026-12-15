"""Replay a stock event twice and read one alert from two devices.

Run with uv run python examples/agent_patterns/durable_restock.py.
Use the sqlalchemy extra and aiosqlite for this local example.
"""

import asyncio
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.ext.asyncio import create_async_engine

from agents import Agent
from agents.extensions.durable_background import (
    BackgroundEvent,
    Conversation,
    DurableBackgroundAgents,
)
from agents.extensions.sqlalchemy_background import SQLAlchemyBackgroundStore
from agents.testing import ScriptedModel, assistant_message, function_call


async def demo(path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    store = SQLAlchemyBackgroundStore(engine)
    await store.create_tables()
    watch = Conversation("customer-1", "stock-alerts")
    alerts: dict[str, str] = {}

    async def authorize(chat: Conversation) -> bool:
        # Check the authenticated account, watch ownership and consent in the application.
        return chat == watch

    async def deliver(chat: Conversation, event: BackgroundEvent) -> None:
        if not await authorize(chat) or event.text is None:
            raise PermissionError
        # A real channel must accept this key once, including after a lost acknowledgment.
        alerts.setdefault(event.run_id, event.text)

    assistant = Agent(
        name="Assistant",
        model=ScriptedModel(
            [
                [function_call("read_background_result", {}, call_id="read")],
                [assistant_message("The blue phone is back at Pine Street.")],
            ]
        ),
    )
    inventory = Agent(name="inventory", model=ScriptedModel([[assistant_message("In stock.")]]))
    service = DurableBackgroundAgents(
        store,
        assistant,
        [inventory],
        authorize=authorize,
        deliver=deliver,
    )

    async def on_stock_event(watch_id: str) -> str:
        chat = service.chat(account_id=watch.account_id, session_id=watch.session_id)
        return await chat.start(
            "inventory", "Check the blue phone at Pine Street.", request_id=watch_id
        )

    # The shopper is offline. The inventory system may replay the same event.
    task = await on_stock_event("watch-1")
    worker = asyncio.create_task(service.run_worker())
    try:
        replays = await asyncio.gather(on_stock_event("watch-1"), on_stock_event("watch-1"))
        assert all(replayed == task for replayed in replays)

        async def reconnect() -> str:
            device = service.chat(account_id=watch.account_id, session_id=watch.session_id)
            async with aclosing(device.stream()) as events:
                async for event in events:
                    if event.type in ("reply_failed", "delivery_failed"):
                        raise RuntimeError("Failed to deliver the stock alert.")
                    if event.type == "delivered" and event.task_id == task:
                        return event.run_id
            raise RuntimeError("Stream closed before delivery.")

        phone, tablet = await asyncio.gather(reconnect(), reconnect())
        assert phone == tablet and len(alerts) == 1
        print(alerts[phone])
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await engine.dispose()


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        asyncio.run(asyncio.wait_for(demo(Path(folder) / "restock.db"), 30))
