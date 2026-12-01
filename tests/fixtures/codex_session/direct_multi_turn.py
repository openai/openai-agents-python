"""Inspect then clean a CSV in one session on a direct exec server.

Set OPENAI_API_KEY and run from the SDK root in the native wheel environment.
    python tests/fixtures/codex_session/direct_multi_turn.py
"""

import asyncio
import csv
import hashlib
import os
import secrets
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from _model import model_name

from agents.models._codex_sandbox import Sandbox
from agents.models._codex_session.agent import Agent
from agents.models._codex_session.events import ItemCompleted, TextDelta
from agents.models._codex_session.items import MessageItem

ORDERS = """order_id,item
A12,tea
B07,coffee
A12,tea
C18,tea
B07,coffee
"""


async def clean_orders(box: Sandbox) -> None:
    agent = Agent(model=model_name())
    async with agent.session(sandbox=box) as session:
        review = await session.run(
            "Read orders.csv and list the repeated order IDs. Leave the file as is."
        )
        print(review.final_output)
        if not all(order in (review.final_output or "") for order in ("A12", "B07")):
            raise ValueError("Expected the review to identify A12 and B07")

        async for event in session.stream(
            "Remove the duplicates you found, keeping the first of each in its original order. "
            "Write the result to cleaned.csv."
        ):
            if isinstance(event, TextDelta):
                print(event.delta, end="", flush=True)
            elif isinstance(event, ItemCompleted) and isinstance(event.item, MessageItem):
                print()


@asynccontextmanager
async def direct_listener(directory: Path) -> AsyncIterator[Sandbox]:
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    server = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "agents.models._codex_sandbox",
        "--listen",
        "ws://127.0.0.1:0",
        env={
            **{key: os.environ[key] for key in ("PATH", "CODEX_PATH") if key in os.environ},
            "AGENTS_CODEX_SANDBOX_TOKEN_SHA256": digest,
        },
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert server.stdout is not None
        line = await asyncio.wait_for(server.stdout.readline(), timeout=15)
        if not line:
            raise RuntimeError("Direct listener exited before announcing its address")
        yield Sandbox(id="orders", url=line.decode().strip(), cwd=directory, token=token)
    finally:
        with suppress(ProcessLookupError):
            server.terminate()
        try:
            await asyncio.wait_for(server.wait(), timeout=5)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                server.kill()
            await server.wait()


async def main() -> None:
    with TemporaryDirectory() as directory:
        workspace = Path(directory)
        (workspace / "orders.csv").write_text(ORDERS)
        async with direct_listener(workspace) as box:
            await clean_orders(box)

        with (workspace / "cleaned.csv").open(newline="") as file:
            rows = list(csv.reader(file))
        expected = [
            ["order_id", "item"],
            ["A12", "tea"],
            ["B07", "coffee"],
            ["C18", "tea"],
        ]
        if rows != expected:
            raise ValueError(f"Unexpected cleaned orders: {rows}")
        print("Verified all three distinct orders, in order.")


if __name__ == "__main__":
    asyncio.run(main())
