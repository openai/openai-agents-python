"""Recover a reservation when the first A2A reply never reaches the client."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from a2a.helpers.proto_helpers import get_artifact_text, new_text_artifact
from a2a.server.agent_execution import SimpleRequestContextBuilder
from a2a.server.context import ServerCallContext
from a2a.server.id_generator import IDGenerator, IDGeneratorContext
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState, TaskStatus

from agents import Agent, RunConfig
from agents.decorators import tool
from agents.extensions.a2a import A2AExecutor
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import CARD, request


@dataclass(frozen=True)
class Order:
    context_id: str
    message_id: str
    revision: int
    quantity: int


@dataclass
class ReservedID(IDGenerator):
    """Give the handler the ID the service committed before starting the agent."""

    task_id: str

    def generate(self, context: IDGeneratorContext) -> str:
        return self.task_id


class Warehouse:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.worker = uuid4().hex  # A new identity for each worker lifetime.
        db.executescript("""
            CREATE TABLE IF NOT EXISTS requests (
                owner TEXT NOT NULL, context_id TEXT NOT NULL, message_id TEXT NOT NULL,
                revision INTEGER NOT NULL, quantity INTEGER NOT NULL, task_id TEXT UNIQUE NOT NULL,
                worker TEXT, dispatched INTEGER NOT NULL DEFAULT 0, reply BLOB,
                PRIMARY KEY (owner, context_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS reservations (task_id TEXT PRIMARY KEY, receipt TEXT NOT NULL);
        """)

    def lookup(self, owner: str, context_id: str, message_id: str) -> Task | None:
        """Use the authenticated owner, even when the client knows both public IDs."""
        row = self.db.execute(
            "SELECT task_id, reply FROM requests WHERE owner=? AND context_id=? AND message_id=?",
            (owner, context_id, message_id),
        ).fetchone()
        if row is None:
            return None
        task_id, reply = row
        if reply is not None:
            return Task.FromString(reply)
        return Task(
            id=task_id, context_id=context_id, status=TaskStatus(state=TaskState.TASK_STATE_WORKING)
        )

    def claim(self, owner: str, order: Order) -> tuple[Task, bool]:
        """Bind one validated order to a task. Only the winner starts the handler."""
        key = (owner, order.context_id, order.message_id)
        # Write first, so SQLite serializes competing claims. Never await inside this transaction.
        with self.db:
            self.db.execute(
                """INSERT INTO requests (owner, context_id, message_id, revision, quantity, task_id)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(owner, context_id, message_id) DO NOTHING""",
                (*key, order.revision, order.quantity, uuid4().hex),
            )
            saved = self.db.execute(
                "SELECT revision, quantity FROM requests WHERE owner=? AND context_id=? AND message_id=?",
                key,
            ).fetchone()
            if saved != (order.revision, order.quantity):
                raise ValueError("The request key already belongs to different input")
            task = self.lookup(*key)
            assert task is not None
            claim = self.db.execute(
                "UPDATE requests SET worker=? WHERE task_id=? AND worker IS NULL AND reply IS NULL",
                (self.worker, task.id),
            )
            return task, claim.rowcount == 1

    def dispatch(self, task_id: str) -> None:
        # Record intent before contacting a system that could commit without returning a receipt.
        with self.db:
            change = self.db.execute(
                """UPDATE requests SET dispatched=1
                   WHERE task_id=? AND worker=? AND dispatched=0 AND reply IS NULL""",
                (task_id, self.worker),
            )
            if change.rowcount != 1:
                raise RuntimeError("Lost ownership or already dispatched")

    def reserve(self, task_id: str, quantity: int) -> str:
        self.dispatch(task_id)
        receipt = f"Reserved {quantity} blue mugs."
        # This separate commit stands in for a warehouse with its own durable records.
        with self.db:
            self.db.execute("INSERT INTO reservations VALUES (?, ?)", (task_id, receipt))
        return receipt

    def _publish(self, task: Task, worker: str) -> None:
        change = self.db.execute(
            "UPDATE requests SET reply=? WHERE task_id=? AND worker=? AND reply IS NULL",
            (task.SerializeToString(), task.id, worker),
        )
        if change.rowcount != 1:
            raise RuntimeError("The worker no longer owns this task")

    def recover(self, stopped_worker: str) -> list[str]:
        """Run only after the supervisor confirms this particular worker has stopped."""
        review = []
        with self.db:
            # Only work that never reached dispatch can be claimed again.
            self.db.execute(
                "UPDATE requests SET worker=NULL WHERE worker=? AND dispatched=0 AND reply IS NULL",
                (stopped_worker,),
            )
            rows = self.db.execute(
                """SELECT task_id, context_id, receipt FROM requests LEFT JOIN reservations USING (task_id)
                   WHERE worker=? AND reply IS NULL""",
                (stopped_worker,),
            ).fetchall()
            for task_id, context_id, receipt in rows:
                if receipt is None:
                    review.append(task_id)
                    continue
                # Rebuild the public result from the warehouse, without invoking the agent again.
                task = Task(
                    id=task_id,
                    context_id=context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_COMPLETED),
                    artifacts=[new_text_artifact("Result", receipt)],
                )
                self._publish(task, stopped_worker)
        return review

    async def send(self, owner: str, order: Order) -> Task:
        task, claimed = self.claim(owner, order)
        if not claimed:
            return task

        @tool(failure_error_function=None)
        async def reserve() -> str:
            return self.reserve(task.id, order.quantity)

        model = ScriptedModel([[function_call("reserve", {}, call_id="reservation")]])
        agent = Agent(
            name="Inventory", model=model, tools=[reserve], tool_use_behavior="stop_on_first_tool"
        )
        handler = DefaultRequestHandler(
            agent_executor=A2AExecutor(agent, run_config=RunConfig(tracing_disabled=True)),
            task_store=InMemoryTaskStore(),
            agent_card=CARD,
            request_context_builder=SimpleRequestContextBuilder(
                task_id_generator=ReservedID(task.id)
            ),
        )
        try:
            params = request(f"Reserve {order.quantity} blue mugs.")
            params.message.context_id = order.context_id
            params.message.message_id = order.message_id
            result = await handler.on_message_send(params, ServerCallContext())
            # Even a failed agent run can leave a committed reservation.
            if (
                not isinstance(result, Task)
                or result.id != task.id
                or result.status.state != TaskState.TASK_STATE_COMPLETED
            ):
                raise RuntimeError("Check the reservation before retrying")
            with self.db:
                self._publish(result, self.worker)
            return result
        finally:
            await handler.aclose()


async def main() -> None:
    owner = "alice"  # Supplied by the service's authentication layer.
    order = Order(context_id="cart", message_id="order-7", revision=1, quantity=2)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "warehouse.db"
        with closing(sqlite3.connect(path)) as db:
            # Discard the entire first reply, including the task ID.
            service = Warehouse(db)
            await service.send(owner, order)

        with closing(sqlite3.connect(path)) as db:
            service = Warehouse(db)
            task = service.lookup(owner, order.context_id, order.message_id)
            assert task is not None
            print("Recovered without resending:", get_artifact_text(task.artifacts[0]))
            replay = await service.send(owner, order)
            assert replay == task
            print(
                "Reservations after replay:",
                db.execute("SELECT count(*) FROM reservations").fetchone()[0],
            )

            # Simulate a worker stopping before it saves two other replies.
            stopped = service.worker
            committed, _ = service.claim(owner, replace(order, message_id="order-8"))
            service.reserve(committed.id, order.quantity)
            uncertain, _ = service.claim(owner, replace(order, message_id="order-9"))
            service.dispatch(uncertain.id)

        with closing(sqlite3.connect(path)) as db:
            service = Warehouse(db)
            review = service.recover(stopped)
            recovered = service.lookup(owner, order.context_id, "order-8")
            assert recovered is not None and recovered.id == committed.id
            print("Recovered from receipt:", get_artifact_text(recovered.artifacts[0]))
            assert review == [uncertain.id]
            print("Needs review: order-9")


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
