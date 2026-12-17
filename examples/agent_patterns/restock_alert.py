"""Close a shopping chat and recover one restock alert on two devices. No API key needed."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agents import Agent, Model, Runner, SQLiteSession
from agents.extensions.alerts import AlertInbox, SQLiteAlertInbox
from agents.testing import ScriptedModel, assistant_message


def inbox(path: Path, account: str, action: str) -> AlertInbox:
    """Bind the account and action on the server after authentication."""

    def authorize(cursor: sqlite3.Cursor, owner: str, watch: str, operation: str) -> bool:
        if operation != action:
            return False
        return (
            cursor.execute(
                "SELECT 1 FROM watches WHERE account=? AND id=? AND enabled=1", (owner, watch)
            ).fetchone()
            is not None
        )

    return SQLiteAlertInbox(path, account_id=account, authorize=authorize)


async def open_chat(path: Path, account: str, model: str | Model) -> str:
    # Simulate the signed-in customer enabling an alert for a blue phone at Pine Street.
    # In production the app owns the watch, its ID and the customer's permission.
    watch = uuid4().hex
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE watches (account TEXT, id TEXT PRIMARY KEY, enabled INTEGER)")
        db.execute("INSERT INTO watches VALUES (?, ?, 1)", (account, watch))

    assistant = Agent(
        name="Shopping assistant",
        model=model,
        instructions=(
            "The customer has enabled a restock alert for the blue phone at Pine Street. "
            "In one sentence, explain that a restock alert will appear in the app inbox. "
            "Do not promise a push notification, a reservation or current stock."
        ),
    )
    with closing(SQLiteSession("shopping", db_path=path)) as session:
        confirmation = await Runner.run(
            assistant,
            "Where will I see the alert if I close this chat?",
            session=session,
            run_config={"tracing_disabled": True},
        )
        print(confirmation.final_output)
    return watch


async def restock(worker: AlertInbox, watch: str) -> None:
    # The inventory service has matched this observation to the one-shot watch.
    await worker.publish(watch, "The blue phone was in stock at Pine Street on May 8 at 10 AM.")


async def main() -> None:
    with TemporaryDirectory() as folder:
        path = Path(folder) / "shop.db"
        account = "shopper"
        model = ScriptedModel([[assistant_message("Check your app inbox when you return.")]])
        watch = await open_chat(path, account, model)

        # The chat is closed. A new worker can replay the same event safely.
        await restock(inbox(path, account, "publish"), watch)
        await restock(inbox(path, account, "publish"), watch)

        phone, tablet = await asyncio.gather(
            inbox(path, account, "receive").receive(watch),
            inbox(path, account, "receive").receive(watch),
        )
        assert phone and tablet and phone.id == tablet.id == watch
        assert phone.text == tablet.text and phone.is_new != tablet.is_new

        retry = await inbox(path, account, "receive").receive(watch)
        assert retry and not retry.is_new

        # Always show the card, even if a device missed the first response.
        screens: dict[str, dict[str, str]] = {"phone": {}, "tablet": {}}
        for device, alert in (("phone", phone), ("tablet", tablet), ("phone", retry)):
            screens[device][alert.id] = alert.text
            if alert.is_new:
                print(f"New alert on {device}. {alert.text}")
        assert screens["phone"] == screens["tablet"] == {watch: phone.text}
        print("Both devices show one inbox card after a retry.")
        model.assert_complete()


if __name__ == "__main__":
    asyncio.run(main())
