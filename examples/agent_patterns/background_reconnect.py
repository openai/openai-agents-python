"""Two devices reconnect to one restock watch. Run without an API key."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from agents import Agent
from agents.extensions.sqlite_reply_inbox import InboxMessage, ReplyInput, SQLiteReplyInbox
from agents.testing import ScriptedModel, assistant_message, function_call


async def reconnect(
    path: Path, supervisor: Agent, customer: str, chat: str, watch: str
) -> InboxMessage | None:
    # Take customer from the signed-in session. The app keeps approved current
    # with ownership, consent, availability and whether the chat is idle.
    def load(cursor: sqlite3.Cursor) -> ReplyInput | None:
        row = cursor.execute(
            """SELECT result, history FROM watches
               WHERE customer=? AND chat=? AND id=? AND approved=1""",
            (customer, chat, watch),
        ).fetchone()
        if row is None:
            return None
        return ReplyInput(
            agent_name="Inventory", output=row["result"], history=json.loads(row["history"])
        )

    inbox = SQLiteReplyInbox(path, account_id=customer, session_id=chat)
    return await inbox.publish(supervisor, result_id=watch, load=load)


async def main() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "shop.db"
        key = "shopper", "chat-1", "watch-1"
        history = [
            {"role": "user", "content": "Tell me when the blue phone is back."},
            {"role": "assistant", "content": "I'll let you know here."},
        ]
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE watches (
                    customer TEXT, chat TEXT, id TEXT, approved INTEGER,
                    history TEXT, result TEXT, PRIMARY KEY(customer, id)
                )
            """)
            db.execute(
                "INSERT INTO watches VALUES(?,?,?,1,?,?)",
                (*key, json.dumps(history), "The blue phone is in stock at Pine Street."),
            )
        model = ScriptedModel(
            [
                [function_call("read_background_result", {}, call_id="read")],
                [assistant_message("You can pick up the blue phone at Pine Street.")],
            ]
        )
        supervisor = Agent(name="Assistant", model=model)
        phone, tablet = await asyncio.gather(
            reconnect(path, supervisor, *key), reconnect(path, supervisor, *key)
        )
        retry = await reconnect(path, supervisor, *key)  # Lost acknowledgment.
        assert phone and tablet and retry
        assert phone.id == tablet.id == retry.id == "watch-1"
        assert phone.is_new != tablet.is_new and not retry.is_new
        assert len(model.calls) == 2  # One preparation reads the result and answers.
        print(retry.text)


if __name__ == "__main__":
    asyncio.run(main())
