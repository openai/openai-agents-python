"""Exercise MongoDBSession against a disposable mongod or an explicit test deployment."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Literal

import pytest

pytest.importorskip("pymongo")

from pymongo import AsyncMongoClient, MongoClient, monitoring
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DocumentTooLarge, DuplicateKeyError

from agents import Agent, Runner, TResponseInputItem
from agents.extensions.memory import MongoDBSession
from agents.testing import ScriptedModel, assistant_message

MONGO_IMAGE = (
    "mongodb/mongodb-community-server:8.0-ubi9"
    "@sha256:973c6a8fd1f9430e83fdf679ecc065130be20c9394f7dc546c11a3c516094ab9"
)

# The first test also pulls the image and waits for mongod to accept connections.
pytestmark = [pytest.mark.containers, pytest.mark.timeout(300)]


@dataclass(repr=False)
class MongoServer:
    """Keep the optional connection URI out of pytest fixture representations."""

    uri: str


@pytest.fixture(scope="module")
def server() -> Iterator[MongoServer]:
    if uri := os.environ.get("OPENAI_AGENTS_INTEGRATION_MONGODB_URI"):
        yield MongoServer(uri)
        return

    docker = pytest.importorskip("docker")
    pytest.importorskip("testcontainers")
    from testcontainers.core.container import DockerContainer

    try:
        with closing(docker.from_env()) as client:
            client.ping()
    except docker.errors.DockerException:
        pytest.skip("Docker daemon is not available for MongoDB integration tests")

    # Publish the unauthenticated server only on the local loopback interface.
    container = DockerContainer(MONGO_IMAGE).with_bind_ports(27017, ("127.0.0.1", None))
    try:
        container.start()
        uri = f"mongodb://127.0.0.1:{container.get_exposed_port(27017)}"
        with MongoClient(uri, serverSelectionTimeoutMS=60_000) as probe:
            probe.admin.command("ping")
        yield MongoServer(uri)
    finally:
        container.stop()


class Commands(monitoring.CommandListener):
    """Observe real driver commands without retaining request or response payloads."""

    def __init__(self) -> None:
        self.count = 0
        self.cancel_on_insert: asyncio.Task[None] | None = None

    def started(self, event: monitoring.CommandStartedEvent) -> None:
        self.count += 1
        if event.command_name == "insert" and self.cancel_on_insert is not None:
            self.cancel_on_insert.cancel()
            self.cancel_on_insert = None

    def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
        pass

    def failed(self, event: monitoring.CommandFailedEvent) -> None:
        pass


@pytest.fixture
def commands() -> Commands:
    return Commands()


@pytest.fixture
async def db(server: MongoServer, commands: Commands) -> AsyncIterator[AsyncDatabase[Any]]:
    client = None
    try:
        client = AsyncMongoClient(server.uri, event_listeners=[commands])
    except Exception:
        # Construction errors can include the optional connection configuration.
        pass
    if client is None:
        # Leave the handler first so pytest does not retain the driver exception.
        pytest.fail("MongoDB integration client construction failed", pytrace=False)

    async with client as client:
        database = client[f"agents_it_{uuid.uuid4().hex}"]
        try:
            yield database
        finally:
            await client.drop_database(database)


def user(content: str) -> TResponseInputItem:
    return {"role": "user", "content": content}


def session_for(db: AsyncDatabase[Any], **options: Any) -> MongoDBSession:
    return MongoDBSession("test", client=db.client, database=db.name, **options)


async def test_first_write_creates_indexes(db: AsyncDatabase[Any]) -> None:
    await session_for(db).add_items([user("first")])
    indexes = await db.agent_messages.index_information()
    assert any(
        index["key"] == [("session_id", 1), ("generation", 1), ("seq", 1)]
        for index in indexes.values()
    )
    with pytest.raises(DuplicateKeyError):
        await db.agent_sessions.insert_one({"session_id": "test"})


async def test_ordering_limits_and_custom_collections(db: AsyncDatabase[Any]) -> None:
    session = session_for(
        db, sessions_collection="meta", messages_collection="history", session_settings={"limit": 3}
    )
    items = [user(str(i)) for i in range(5)]
    await session.add_items(items[:3])
    await session.add_items(items[3:])

    assert set(await db.list_collection_names()) == {"meta", "history"}
    assert await session.get_items() == items[-3:]
    assert await session.get_items(limit=5) == items
    assert await session.get_items(limit=1) == items[-1:]
    assert await session.get_items(limit=0) == []


async def test_oversized_batch_fails_atomically(db: AsyncDatabase[Any]) -> None:
    session = session_for(db)
    await session.add_items([user("kept")])
    # Each item fits on its own, but their combined BSON document exceeds 16 MiB.
    item = user("x" * (9 * 1024 * 1024))
    with pytest.raises(DocumentTooLarge):
        await session.add_items([item, item])
    assert await session.get_items() == [user("kept")]


async def test_corrupt_tail_does_not_hide_valid_items(db: AsyncDatabase[Any]) -> None:
    session = session_for(db)
    await session.add_items([user("first"), user("second")])
    corrupt = await db.agent_messages.insert_one(
        {"session_id": "test", "seq": 3, "generation": 0, "message_data": 12345}
    )
    assert await session.get_items() == [user("first"), user("second")]
    assert await session.get_items(limit=1) == [user("second")]
    assert await session.pop_item() == user("second")
    assert await db.agent_messages.find_one({"_id": corrupt.inserted_id}) is None
    assert await session.get_items() == [user("first")]


async def test_clear_hides_legacy_and_late_old_generation_writes(db: AsyncDatabase[Any]) -> None:
    session = session_for(db)
    await session.add_items([user("old")])
    await db.agent_messages.insert_one(
        {"session_id": "test", "seq": 1, "message_data": json.dumps(user("legacy"))}
    )
    assert await session.get_items() == [user("old"), user("legacy")]
    await session.clear_session()
    assert await session.get_items() == []

    # Simulate an insert that reserved its sequence before the clear and finished afterwards.
    await db.agent_messages.insert_one(
        {
            "session_id": "test",
            "seq": 2,
            "generation": 0,
            "message_data": [json.dumps(user("late"))],
        }
    )
    await session.add_items([user("new")])
    assert await session.get_items() == [user("new")]
    assert await session.pop_item() == user("new")
    assert await session.pop_item() is None


async def test_close_respects_client_ownership(db: AsyncDatabase[Any], server: MongoServer) -> None:
    injected = session_for(db)
    await injected.close()
    await injected.add_items([user("shared")])

    owned = MongoDBSession.from_uri("test", uri=server.uri, database=db.name)
    try:
        assert await owned.get_items() == [user("shared")]
    finally:
        await owned.close()
    with pytest.raises(RuntimeError, match="closed"):
        await owned.get_items()
    assert await injected.ping()


async def test_runner_resumes_with_fresh_session(db: AsyncDatabase[Any]) -> None:
    model = ScriptedModel([[assistant_message("Paris")], [assistant_message("France")]])
    agent = Agent(name="Travel", model=model)
    first = await Runner.run(agent, "Where is the Louvre?", session=session_for(db))
    assert first.final_output == "Paris"
    history = await session_for(db).get_items()
    assert history == first.to_input_list()

    second = await Runner.run(agent, "Which country?", session=session_for(db))
    assert second.final_output == "France"
    assert model.calls[1].input == [*history, user("Which country?")]
    assert await session_for(db).get_items() == second.to_input_list()


async def test_cancellation_during_insert_settles_batch(
    db: AsyncDatabase[Any], commands: Commands
) -> None:
    session = session_for(db)
    batch = [user("one"), user("two")]
    # Cancel the caller when PyMongo starts the insert, after the sequence reservation.
    task = asyncio.create_task(session.add_items(batch))
    commands.cancel_on_insert = task
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await session.get_items() == batch
    await session.add_items([user("next")])
    assert await session.get_items() == [*batch, user("next")]


def turn(worker: int, index: int) -> list[TResponseInputItem]:
    return [
        user(f"{worker}-{index}-question"),
        {"role": "assistant", "content": f"{worker}-{index}-reply"},
    ]


def run_worker(
    server: MongoServer,
    database: str,
    worker: int,
    operation: Literal["write", "pop"],
    count: int,
    barrier: Any,
    results: Any,
) -> None:
    async def run() -> None:
        async with AsyncMongoClient(server.uri) as client:
            session = session_for(client[database])
            # Warm connections and indexes without creating the session metadata.
            await session.get_items(limit=0)
            barrier.wait(timeout=60)
            start = perf_counter()
            if operation == "pop":
                popped = [await session.pop_item() for _ in range(count)]
                results.put((start, perf_counter(), popped))
                return

            for index in range(count):
                batch = turn(worker, index)
                try:
                    await session.add_items(batch)
                except DuplicateKeyError as exc:
                    # Only the caller retries a race on the first metadata upsert.
                    if index != 0 or (exc.details or {}).get("keyPattern") != {"session_id": 1}:
                        raise
                    await session.add_items(batch)
            results.put((start, perf_counter(), []))

    asyncio.run(run())


def run_workers(
    server: MongoServer,
    database: str,
    operation: Literal["write", "pop"],
    *,
    workers: int,
    count: int,
) -> tuple[list[Any], float]:
    # Spawn independent interpreters so no worker inherits an open MongoDB client.
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(workers)
    results = ctx.Queue()
    processes = []
    try:
        for worker in range(workers):
            process = ctx.Process(
                target=run_worker,
                args=(server, database, worker, operation, count, barrier, results),
            )
            process.start()
            processes.append(process)
        # Measure the span of the operations, excluding interpreter and client startup.
        reports = [results.get(timeout=90) for _ in processes]
        starts, ends, outputs = zip(*reports, strict=True)
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        return list(outputs), max(ends) - min(starts)
    finally:
        for process in processes:
            if process.is_alive():
                process.kill()
            process.join()
            process.close()
        results.close()


async def test_concurrent_first_writers(db: AsyncDatabase[Any], server: MongoServer) -> None:
    run_workers(server, db.name, "write", workers=2, count=1)
    first, second = turn(0, 0), turn(1, 0)
    assert await session_for(db).get_items() in (first + second, second + first)
    assert len(await db.agent_messages.distinct("seq")) == 2


async def test_concurrent_tail_pops(db: AsyncDatabase[Any], server: MongoServer) -> None:
    session = session_for(db)
    items = [user(str(i)) for i in range(8)]
    await session.add_items(items)
    (first, second), _ = run_workers(server, db.name, "pop", workers=2, count=4)
    assert sorted(first + second, key=lambda item: item["content"]) == items
    assert await session.get_items() == []


async def test_performance_cost_shape(
    db: AsyncDatabase[Any], server: MongoServer, commands: Commands
) -> None:
    """Measure commands, read latency and write throughput. Only correctness gates the test."""
    session = session_for(db)
    warmup = user("warm-up")
    await session.add_items([warmup])
    turns = [turn(0, index) for index in range(200)]
    history = [warmup, *(item for batch in turns for item in batch)]

    commands.count = 0
    start = perf_counter()
    for batch in turns:
        await session.add_items(batch)
    sequential_seconds = perf_counter() - start
    commands_per_turn = commands.count / len(turns)

    async def mean_read_ms(limit: int | None) -> float:
        expected = history if limit is None else history[-limit:]
        elapsed = 0.0
        for _ in range(10):
            start = perf_counter()
            items = await session.get_items(limit=limit)
            elapsed += perf_counter() - start
            assert items == expected
        return 1000 * elapsed / 10

    full_ms = await mean_read_ms(None)
    limited_ms = await mean_read_ms(50)

    await session.clear_session()
    workers, count = 4, 50
    _, concurrent_seconds = run_workers(server, db.name, "write", workers=workers, count=count)
    merged = await session.get_items()
    assert len(merged) == workers * count * 2
    for worker in range(workers):
        stream = [item for item in merged if item["content"].startswith(f"{worker}-")]
        assert stream == [item for index in range(count) for item in turn(worker, index)]

    print(
        f"MONGODB_SESSION_BENCHMARK items={len(history)} commands_per_turn={commands_per_turn:.2f}"
        f" sequential_turns_per_second={len(turns) / sequential_seconds:.1f}"
        f" mean_full_read_ms={full_ms:.3f} mean_limit_50_read_ms={limited_ms:.3f}"
        f" workers={workers} concurrent_turns_per_second={workers * count / concurrent_seconds:.1f}"
    )
