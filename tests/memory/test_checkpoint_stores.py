"""Exercise the same opaque checkpoint contract through Runner and local databases."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from agents import (
    Agent,
    ResumableSession,
    ResumableSessionError,
    ResumableSessionStore,
    RunConfig,
    Runner,
)
from agents.extensions.memory._postgres_checkpoint_store import PostgresSessionStore
from agents.memory._checkpoint_stores import InMemorySessionStore, SQLiteSessionStore
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message

CONFIG = RunConfig(tracing_disabled=True)


@pytest.fixture(scope="module")
def postgres() -> Iterator[str]:
    """Start only a private Unix-socket server, never a configured application database."""
    pytest.importorskip("asyncpg")
    if os.name != "posix" or os.geteuid() == 0:
        pytest.skip("initdb needs a non-root Unix user")
    ctl = shutil.which("pg_ctl")
    config = shutil.which("pg_config")
    if ctl:
        binaries = Path(ctl).parent
    elif config:
        binaries = Path(subprocess.check_output([config, "--bindir"], text=True).strip())
    else:
        pytest.skip("PostgreSQL server tools are unavailable")
    if not all((binaries / name).is_file() for name in ("initdb", "pg_ctl", "postgres")):
        pytest.skip("PostgreSQL server tools are unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        data = Path(root) / "data"
        subprocess.run(
            [
                binaries / "initdb",
                "-D",
                data,
                "-U",
                "sdk",
                "--auth-local=trust",
                "--auth-host=reject",
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            timeout=60,
            stdout=subprocess.DEVNULL,
        )
        pg = [str(binaries / "pg_ctl"), "-D", str(data), "-w", "-t", "30"]
        subprocess.run(
            [
                *pg,
                "start",
                "-l",
                Path(root) / "server.log",
                "-o",
                f"-c listen_addresses='' -k {root} -c unix_socket_permissions=0700 -p 5432",
            ],
            check=True,
            timeout=40,
        )
        try:
            yield root
        finally:
            subprocess.run([*pg, "stop", "-m", "fast"], check=True, timeout=40)


@pytest_asyncio.fixture(params=["memory", "sqlite", "postgres"], loop_scope="function")
async def stores(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[ResumableSessionStore, ResumableSessionStore]]:
    if request.param == "memory":
        memory = InMemorySessionStore()
        yield memory, memory
    elif request.param == "sqlite":
        path = tmp_path / "sessions.db"
        yield SQLiteSessionStore(path), SQLiteSessionStore(path)
    else:
        root = request.getfixturevalue("postgres")
        import asyncpg  # type: ignore[import-untyped]

        async with asyncpg.create_pool(
            host=root,
            port=5432,
            user="sdk",
            database="postgres",
            min_size=1,
            max_size=3,
            timeout=5,
            command_timeout=15,
        ) as pool:
            namespace = uuid4().hex
            left, right = (PostgresSessionStore(pool, namespace=namespace) for _ in range(2))
            await asyncio.gather(left.initialize(), right.initialize())
            yield left, right


async def test_one_writer_creates_or_replaces_the_exact_checkpoint(stores):
    left, right = stores
    assert await left.load("id") is None
    assert not await left.save("id", "wrong", expected="missing")
    expected = None
    for values in [('{"a":1}', '{ "a": 1 }'), ("next", "other")]:
        won = await asyncio.gather(
            left.save("id", values[0], expected=expected),
            right.save("id", values[1], expected=expected),
        )
        assert sorted(won) == [False, True]
        expected = values[won.index(True)]
        assert not await right.save("id", "stale", expected=values[won.index(False)])
        assert await left.load("id") == expected


async def test_only_the_claim_owner_runs_and_other_sessions_progress(stores):
    first, second = stores
    session = await ResumableSession.create(first)
    stale = await ResumableSession.resume(second, session.session_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(call: ModelCall) -> list[Any]:
        entered.set()
        await release.wait()
        return [assistant_message("winner")]

    task = asyncio.create_task(
        Runner.run(
            Agent(name="owner", model=ScriptedModel([ModelStep.respond(hold)])),
            "first",
            session=session,
            run_config=CONFIG,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 10)
        with pytest.raises(ResumableSessionError) as active:
            await ResumableSession.resume(second, session.session_id)
        assert active.value.reason == "active"
        loser = ScriptedModel([])
        with pytest.raises(ResumableSessionError) as conflict:
            await Runner.run(
                Agent(name="loser", model=loser), "stale", session=stale, run_config=CONFIG
            )
        assert conflict.value.reason == "conflict" and not loser.calls
        other = await ResumableSession.create(second)
        result = await Runner.run(
            Agent(name="other", model=ScriptedModel([[assistant_message("independent")]])),
            "another",
            session=other,
            run_config=CONFIG,
        )
        assert result.final_output == "independent"
    finally:
        release.set()
        result = await asyncio.wait_for(task, 10)
    assert result.final_output == "winner"
    current = await ResumableSession.resume(second, session.session_id)
    model = ScriptedModel([[assistant_message("continued")]])
    follow = Runner.run_streamed(
        Agent(name="next", model=model), "next", session=current, run_config=CONFIG
    )
    async for _ in follow.stream_events():
        pass
    assert follow.final_output == "continued"
    assert "winner" in json.dumps(model.calls[0].input)


@pytest.mark.parametrize("committed", [False, True])
async def test_custom_store_loses_final_ack_without_retry(
    stores: tuple[ResumableSessionStore, ResumableSessionStore], committed: bool
) -> None:
    first, second = stores

    class UncertainStore:
        writes = 0

        async def load(self, session_id: str) -> str | None:
            return await first.load(session_id)

        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            self.writes += 1
            if self.writes != 3:
                return await first.save(session_id, value, expected=expected)
            if committed:
                assert await first.save(session_id, value, expected=expected)
            raise ConnectionError("lost acknowledgement")

    store = UncertainStore()
    session = await ResumableSession.create(store)
    model = ScriptedModel([[assistant_message("done")]])
    turn = Runner.run(
        Agent(name="worker", model=model), "question", session=session, run_config=CONFIG
    )
    if committed:
        assert (await turn).final_output == "done"
        assert (
            await ResumableSession.resume(second, session.session_id)
        ).session_id == session.session_id
    else:
        with pytest.raises(ResumableSessionError) as failed:
            await turn
        assert failed.value.reason == "unavailable"
        with pytest.raises(ResumableSessionError) as active:
            await ResumableSession.resume(second, session.session_id)
        assert active.value.reason == "active"
    assert store.writes == 3 and len(model.calls) == 1


async def test_sqlite_aborted_update_preserves_previous_record(tmp_path: Path):
    path = tmp_path / "sessions.db"
    store = SQLiteSessionStore(path)
    assert await store.save("id", "prior", expected=None)
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TRIGGER reject_update AFTER UPDATE ON agents_resumable_sessions "
            "BEGIN SELECT RAISE(ABORT, 'private database detail'); END"
        )
    with pytest.raises(ResumableSessionError) as failed:
        await store.save("id", "new", expected="prior")
    assert failed.value.reason == "unavailable" and failed.value.__context__ is None
    assert await SQLiteSessionStore(path).load("id") == "prior"


async def test_rejected_input_releases_claim_without_changing_history(stores):
    first, second = stores
    session = await ResumableSession.create(first)
    model = ScriptedModel([[assistant_message("prior")], [assistant_message("retry")]])
    agent = Agent(name="worker", model=model)
    await Runner.run(agent, "first", session=session, run_config=CONFIG)
    before = json.loads(await second.load(session.session_id))

    def reject(history, new):
        raise ValueError("reject input")

    config = RunConfig(tracing_disabled=True, session_input_callback=reject)
    with pytest.raises(ValueError, match="reject input"):
        await Runner.run(agent, "rejected", session=session, run_config=config)
    after = json.loads(await second.load(session.session_id))
    assert after["status"] == "ready" and after["history"] == before["history"]
    assert len(model.calls) == 1
    fresh = await ResumableSession.resume(second, session.session_id)
    assert (
        await Runner.run(agent, "again", session=fresh, run_config=CONFIG)
    ).final_output == "retry"
    assert len(model.calls) == 2


def _direct_postgres(root: str, namespace: str):
    import asyncpg

    async def connect():
        return await asyncpg.connect(
            host=root, port=5432, user="sdk", database="postgres", timeout=5, command_timeout=15
        )

    return PostgresSessionStore(namespace=namespace, connect=connect)


@pytest.fixture(params=["memory", "sqlite", "postgres"])
def live_stores(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "memory":
        store = InMemorySessionStore()
        return store, store
    if request.param == "sqlite":
        path = tmp_path / "sessions.db"
        return SQLiteSessionStore(path), SQLiteSessionStore(path)
    root = request.getfixturevalue("postgres")
    namespace = uuid4().hex
    return _direct_postgres(root, namespace), _direct_postgres(root, namespace)


async def test_live_turn_excludes_first_create_and_preserves_runner_claim(live_stores):
    left, right = live_stores
    if isinstance(left, PostgresSessionStore):
        await left.initialize()
    session = await ResumableSession.create(left)
    key = session.session_id
    saved = await right.load(key)
    async with left.lock(key) as turn:
        assert turn.value is None
        turn.value = "first"

        async def contend():
            async with right.lock(key):
                pytest.fail("contender entered the live turn")

        with pytest.raises(ResumableSessionError) as busy:
            await asyncio.wait_for(contend(), 2)
        assert busy.value.reason == "active"
        async with right.lock("independent") as other:
            other.value = "other"
        assert (await ResumableSession.resume(right, key)).session_id == key
    turn.value = "late"
    async with right.lock(key) as fresh:
        assert fresh.value == "first"
    assert await right.load(key) == saved


async def test_failed_and_cancelled_live_turns_release_the_previous_value(live_stores):
    left, right = live_stores
    if isinstance(left, PostgresSessionStore):
        await left.initialize()
    async with left.lock("id") as turn:
        turn.value = "prior"
    with pytest.raises(ValueError, match="caller failed"):
        async with right.lock("id") as turn:
            turn.value = "discard"
            raise ValueError("caller failed")
    entered = asyncio.Event()

    async def hold():
        async with left.lock("id") as turn:
            assert turn.value == "prior"
            turn.value = "discard again"
            entered.set()
            await asyncio.Future()

    task = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(entered.wait(), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    async with right.lock("id") as turn:
        assert turn.value == "prior"
        turn.value = "next"
    async with left.lock("id") as turn:
        assert turn.value == "next"


def _hold_live_worker(kind, target, namespace, pipe):
    async def hold():
        store = (
            SQLiteSessionStore(target) if kind == "sqlite" else _direct_postgres(target, namespace)
        )
        async with store.lock("id") as turn:
            pipe.send(turn.value)
            turn.value = "uncommitted"
            pipe.recv()

    asyncio.run(hold())


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
async def test_dead_owner_releases_only_the_live_turn(kind, request, tmp_path):
    import multiprocessing

    namespace = uuid4().hex
    target = tmp_path / "sessions.db" if kind == "sqlite" else request.getfixturevalue("postgres")
    store = SQLiteSessionStore(target) if kind == "sqlite" else _direct_postgres(target, namespace)
    if isinstance(store, PostgresSessionStore):
        await store.initialize()
    async with store.lock("id") as turn:
        turn.value = "prior"
    assert await store.save("id", "ordinary claim", expected=None)
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe()
    worker = ctx.Process(target=_hold_live_worker, args=(kind, target, namespace, writer))
    worker.start()
    writer.close()
    try:
        assert await asyncio.to_thread(reader.poll, 10) and reader.recv() == "prior"
        with pytest.raises(ResumableSessionError) as busy:
            async with store.lock("id"):
                pytest.fail("entered a turn owned by a different process")
        assert busy.value.reason == "active"
    finally:
        worker.kill()
        worker.join(10)
        reader.close()
    assert worker.exitcode and worker.exitcode != 0

    async def recover():
        while True:
            try:
                async with store.lock("id") as turn:
                    assert turn.value == "prior"
                    turn.value = "next"
                break
            except ResumableSessionError as exc:
                if exc.reason != "active":
                    raise
                await asyncio.sleep(0.01)

    await asyncio.wait_for(recover(), 5)
    async with store.lock("id") as turn:
        assert turn.value == "next"
    assert await store.load("id") == "ordinary claim"


async def test_postgres_disconnected_live_owner_cannot_replace_the_winner(postgres):
    import asyncpg

    connections = []

    async def connect():
        conn = await asyncpg.connect(
            host=postgres, port=5432, user="sdk", database="postgres", timeout=5, command_timeout=15
        )
        connections.append(conn)
        return conn

    namespace = uuid4().hex
    old = PostgresSessionStore(namespace=namespace, connect=connect)
    fresh = _direct_postgres(postgres, namespace)
    await old.initialize()
    with pytest.raises(ResumableSessionError) as error:
        async with old.lock("id") as turn:
            turn.value = "late"
            await connections[-1].close()
            async with fresh.lock("id") as winner:
                winner.value = "winner"
    assert error.value.reason == "unavailable"
    async with fresh.lock("id") as current:
        assert current.value == "winner"
    assert all(conn.is_closed() for conn in connections)
