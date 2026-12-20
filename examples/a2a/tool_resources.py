"""Let a synchronous tool own its database connection on the worker thread."""

import asyncio
import sqlite3
from collections.abc import Callable
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from a2a.server.agent_execution import RequestContext

from agents import Agent, RunConfig, RunContextWrapper
from agents.decorators import tool
from agents.extensions.a2a import A2AExecutor, A2ARunOptions
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.progress import show_updates

Connect = Callable[[], sqlite3.Connection]


@tool
def lookup(ctx: RunContextWrapper[Connect], product: str) -> str:
    # The worker owns the connection even if the caller cancels the run.
    with closing(ctx.context()) as db:
        row = db.execute("SELECT available FROM stock WHERE product = ?", (product,)).fetchone()
        return f"{row[0]} available" if row else "Unknown product"


async def main() -> None:
    model = ScriptedModel([[function_call("lookup", {"product": "blue mugs"}, call_id="stock")]])
    agent = Agent[Connect](
        name="Inventory", model=model, tools=[lookup], tool_use_behavior="stop_on_first_tool"
    )

    with TemporaryDirectory() as directory:
        path = Path(directory) / "inventory.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE stock (product TEXT, available INTEGER)")
            db.execute("INSERT INTO stock VALUES ('blue mugs', 7)")

        def prepare(request: RequestContext) -> A2ARunOptions[Connect]:
            return {"context": partial(sqlite3.connect, path)}

        executor = A2AExecutor(agent, run_config=RunConfig(tracing_disabled=True), prepare=prepare)
        await show_updates(executor, "Check blue mugs")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
