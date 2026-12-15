"""Two reconnects share a restock alert. Run without an API key."""

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory

from agents import Agent
from agents.extensions import background
from agents.testing import ScriptedModel, assistant_message, function_call


async def reconnect(db: sqlite3.Connection, supervisor: Agent, customer: str, watch: str) -> None:
    # Get customer from the authenticated session. A watch belongs to one chat.
    # "approved" means the chat is idle and the customer still wants this available item.
    key = customer, watch

    @asynccontextmanager
    async def transaction() -> AsyncIterator[background.ReplyState | None]:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM watches WHERE customer=? AND id=? AND approved=1", key
            ).fetchone()
            if row is None:
                yield None
                return
            state = background.ReplyState(
                agent_name="Inventory",
                history=json.loads(row["history"]),
                output=row["result"],
                now=time.time(),  # Both connections use the same host clock.
                reply=row["reply"],
                input_hash=row["input_hash"],
                claim=row["claim"],
                claim_until=row["claim_until"],
            )
            yield state
            values = state.reply, state.input_hash, state.claim, state.claim_until
            if values != (row["reply"], row["input_hash"], row["claim"], row["claim_until"]):
                db.execute(
                    """UPDATE watches SET reply=?, input_hash=?, claim=?, claim_until=?
                       WHERE customer=? AND id=?""",
                    (*values, *key),
                )

    text = await background.get_or_prepare_reply(supervisor, transaction=transaction)
    if text is not None:
        # Recheck approval when the inbox accepts the message. Retries reuse the same key.
        with db:
            db.execute(
                """INSERT INTO inbox SELECT customer, id, reply FROM watches
                   WHERE customer=? AND id=? AND approved=1 AND reply=?
                   ON CONFLICT(customer, watch) DO NOTHING""",
                (*key, text),
            )


async def main() -> None:
    with TemporaryDirectory() as directory:
        path = Path(directory) / "shop.db"
        with closing(sqlite3.connect(path)) as phone, closing(sqlite3.connect(path)) as tablet:
            phone.row_factory = tablet.row_factory = sqlite3.Row
            phone.executescript("""
                CREATE TABLE watches (
                    customer TEXT, id TEXT, approved INTEGER, history TEXT, result TEXT,
                    reply TEXT, input_hash TEXT, claim TEXT, claim_until REAL DEFAULT 0,
                    PRIMARY KEY(customer, id)
                );
                CREATE TABLE inbox (
                    customer TEXT, watch TEXT, body TEXT, PRIMARY KEY(customer, watch)
                );
            """)
            history = [
                {"role": "user", "content": "Tell me when the blue phone is back."},
                {"role": "assistant", "content": "I'll let you know here."},
            ]
            key = "shopper", "watch-1"
            with phone:
                phone.execute(
                    "INSERT INTO watches(customer,id,approved,history,result) VALUES(?,?,1,?,?)",
                    (*key, json.dumps(history), "The blue phone is in stock at Pine Street."),
                )
            model = ScriptedModel(
                [
                    [function_call("read_background_result", {}, call_id="read")],
                    [assistant_message("You can pick up the blue phone at Pine Street.")],
                ]
            )
            supervisor = Agent(name="Assistant", model=model)
            await asyncio.gather(
                reconnect(phone, supervisor, *key), reconnect(tablet, supervisor, *key)
            )
            await reconnect(phone, supervisor, *key)  # Retry after losing the acknowledgment.
            [message] = phone.execute("SELECT body FROM inbox").fetchall()
            assert len(model.calls) == 2  # One preparation reads the result and then answers.
            print(message["body"])


if __name__ == "__main__":
    asyncio.run(main())
