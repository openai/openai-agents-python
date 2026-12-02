import asyncio
import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("redis", minversion="7")
from redis.asyncio import Redis
from redis.asyncio.client import Pipeline
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError, WatchError

from openai_agents.codex import ConversationState, RunError, Session, SessionNotFound
from openai_agents.codex.extensions.redis import RedisSessionStorage


def snapshot() -> ConversationState:
    return ConversationState(version=1, thread_id="thread-test", items=[])


def client_for(socket: Path, *, decode_responses: bool = False) -> Redis:
    return Redis(
        unix_socket_path=str(socket),
        decode_responses=decode_responses,
        retry=Retry(NoBackoff(), 0),
    )


@pytest.mark.parametrize("ttl", [True, 0, -1, 1.5])
def test_invalid_ttl(ttl: Any) -> None:
    client = Redis(retry=Retry(NoBackoff(), 0))
    with pytest.raises(ValueError, match="lease TTL"):
        RedisSessionStorage(client, lease_ttl_ms=ttl)


@pytest.mark.parametrize("namespace", ["", " ", "prefix{slot}"])
def test_invalid_namespace(namespace: str) -> None:
    client = Redis(retry=Retry(NoBackoff(), 0))
    with pytest.raises(ValueError, match="namespace"):
        RedisSessionStorage(client, lease_ttl_ms=1000, namespace=namespace)


def test_client_retries_require_explicit_disabling() -> None:
    client = Redis(retry=Retry(NoBackoff(), 1))
    with pytest.raises(ValueError, match="retries"):
        RedisSessionStorage(client, lease_ttl_ms=1000)


@pytest.mark.parametrize("phase", ["acquire", "finish"])
@pytest.mark.parametrize("failure", [WatchError, ConnectionError])
def test_uncertain_transaction_has_no_replay(phase: str, failure: type[Exception]) -> None:
    """Transport orchestration only; no parallel implementation of Redis storage semantics."""

    async def run() -> None:
        client = Redis(retry=Retry(NoBackoff(), 0))
        pipe = MagicMock(spec=Pipeline)
        pipe.__aenter__.return_value = pipe
        pipe.watch = AsyncMock()
        pipe.hgetall = AsyncMock(return_value={})
        pipe.get = AsyncMock(return_value=None)
        pipe.execute = AsyncMock(side_effect=failure("Unconfirmed transaction"))
        if phase == "finish":
            pipe.hget = AsyncMock(return_value=b"owner-token")
            pipe.get.side_effect = [None, b"owner-token"]
            pipe.execute.side_effect = [[], failure("Unconfirmed transaction")]
        storage = RedisSessionStorage(client, lease_ttl_ms=1000)
        try:
            with (
                patch.object(client, "pipeline", return_value=pipe),
                patch.object(
                    client, "execute_command", side_effect=AssertionError("Direct command")
                ),
                patch(
                    "openai_agents.codex.extensions.redis.secrets.token_hex",
                    return_value="owner-token",
                ),
                pytest.raises((RunError, ConnectionError)) as error,
            ):
                async with storage.lock("session") as stored:
                    assert phase == "finish"
                    stored.state = snapshot()
            assert pipe.execute.await_count == (1 if phase == "acquire" else 2)
            if isinstance(error.value, RunError):
                assert error.value.code == (
                    "conversation_acquisition_failed"
                    if phase == "acquire"
                    else "conversation_commit_failed"
                )
        finally:
            await client.aclose()

    asyncio.run(run())


@pytest.fixture
def redis_socket(tmp_path: Path) -> Iterator[Path]:
    executable = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")
    if executable is None:
        pytest.skip("Local Redis required; REDIS_SERVER may name an existing executable")
    assert executable is not None
    socket = tmp_path / "redis.sock"
    with subprocess.Popen(
        [
            executable,
            "--port",
            "0",
            "--unixsocket",
            str(socket),
            "--save",
            "",
            "--appendonly",
            "no",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            yield socket
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@asynccontextmanager
async def connected(socket: Path, *, decode_responses: bool = False) -> AsyncIterator[Any]:
    client = client_for(socket, decode_responses=decode_responses)
    try:

        async def ready() -> None:
            while True:
                try:
                    await cast(Any, client.ping())
                    return
                except ConnectionError:
                    await asyncio.sleep(0.01)

        await asyncio.wait_for(ready(), timeout=5)
        yield client
    finally:
        await client.aclose()


async def expire(client: Any, key: str | bytes) -> None:
    assert await client.pexpire(key, 1)

    async def expired() -> None:
        # The server expires the lease without notifying this client.
        while await client.exists(key):  # noqa: ASYNC110
            await asyncio.sleep(0.001)

    await asyncio.wait_for(expired(), timeout=5)


@pytest.mark.parametrize("decode_responses", [False, True])
def test_snapshot_handoff_busy_and_rollback(redis_socket: Path, decode_responses: bool) -> None:
    async def run() -> None:
        async with connected(redis_socket, decode_responses=decode_responses) as client:
            other = client_for(redis_socket, decode_responses=decode_responses)
            try:
                first = RedisSessionStorage(client, lease_ttl_ms=60_000)
                second = RedisSessionStorage(other, lease_ttl_ms=60_000)
                async with first.lock("session") as stored:
                    assert stored.state is None
                    stored.state = snapshot()
                    with pytest.raises(RunError) as busy:
                        async with second.lock("session"):
                            pytest.fail("Second writer")
                    assert busy.value.code == "conversation_busy"
                    async with second.lock("independent") as independent:
                        assert independent.state is None
                with pytest.raises(ValueError, match="rollback"):
                    async with second.lock("session") as stored:
                        assert stored.state is not None
                        stored.state["items"].append({"partial": True})
                        raise ValueError("rollback")
                async with first.lock("session") as stored:
                    assert stored.state == snapshot()
            finally:
                await other.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("decode_responses", [False, True])
def test_missing_and_corrupt_state(redis_socket: Path, decode_responses: bool) -> None:
    async def run() -> None:
        async with (
            connected(redis_socket) as client,
            connected(redis_socket, decode_responses=decode_responses) as reader,
        ):
            storage = RedisSessionStorage(reader, lease_ttl_ms=60_000)
            with pytest.raises(SessionNotFound):
                async with Session.resume("missing", storage=storage, environment=None):
                    pytest.fail("Missing session")
            assert not await client.keys("*:lease")
            async with storage.lock("session") as stored:
                stored.state = snapshot()
            (record_key,) = await client.keys("*:record")
            for payload in (b"", b'{"private":', b'{"items": []}', b"private\xff", b"[" * 2000):
                await client.hset(record_key, "snapshot", payload)
                with pytest.raises(ValueError) as caught:
                    async with storage.lock("session"):
                        pytest.fail("Corrupt state")
                error = caught.value
                assert not hasattr(error, "doc")
                assert not hasattr(error, "object")
                assert error.__cause__ is None and error.__context__ is None
                assert error.args == ("Invalid Redis conversation snapshot",)
                assert await client.hget(record_key, "snapshot") == payload
                assert not await client.hget(record_key, "owner")
                assert not await client.keys("*:lease")

    asyncio.run(run())


@pytest.mark.parametrize("before_exec", [False, True])
def test_expired_owner_cannot_save_or_unlock(redis_socket: Path, before_exec: bool) -> None:
    async def run() -> None:
        async with connected(redis_socket) as client:
            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            async with storage.lock("session") as stored:
                stored.state = snapshot()
            pipe = client.pipeline()
            execute = pipe.execute
            executions = 0

            async def expire_before_exec(*args: Any, **kwargs: Any) -> Any:
                nonlocal executions
                executions += 1
                if before_exec and executions == 2:
                    (lease_key,) = await client.keys("*:lease")
                    await expire(client, lease_key)
                return await execute(*args, **kwargs)

            with (
                patch.object(client, "pipeline", return_value=pipe),
                patch.object(pipe, "execute", side_effect=expire_before_exec),
                pytest.raises(RunError) as failure,
            ):
                async with storage.lock("session") as stored:
                    assert stored.state is not None
                    stored.state["items"].append({"uncertain": True})
                    if not before_exec:
                        (lease_key,) = await client.keys("*:lease")
                        await expire(client, lease_key)
            assert failure.value.code == (
                "conversation_commit_failed" if before_exec else "conversation_owner_lost"
            )
            assert executions == (2 if before_exec else 1)
            with pytest.raises(RunError) as abandoned:
                async with storage.lock("session"):
                    pytest.fail("Reopened uncertain work")
            assert abandoned.value.code == "conversation_recovery_required"
            (record_key,) = await client.keys("*:record")
            saved = await client.hget(record_key, "snapshot")
            assert saved is not None
            assert ConversationState.from_json(saved) == snapshot()
            assert await client.hget(record_key, "owner")

    asyncio.run(run())


def test_process_replacement_and_abandonment(redis_socket: Path) -> None:
    child_code = """
import asyncio
import os
import sys
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from openai_agents.codex.extensions.redis import RedisSessionStorage

async def run():
    client = Redis(unix_socket_path=sys.argv[1], retry=Retry(NoBackoff(), 0))
    try:
        storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
        async with storage.lock('session') as record:
            assert record.state is not None
            assert record.state.thread_id == 'thread-test'
            if sys.argv[2] == 'crash':
                os._exit(0)
    finally:
        await client.aclose()

asyncio.run(run())
"""

    async def run() -> None:
        async with connected(redis_socket) as client:
            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            async with storage.lock("session") as record:
                record.state = snapshot()
            for mode in ("clean", "crash"):
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-I",
                    "-c",
                    child_code,
                    str(redis_socket),
                    mode,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                try:
                    _, stderr = await asyncio.wait_for(child.communicate(), timeout=10)
                    assert child.returncode == 0, stderr.decode()
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
            (lease_key,) = await client.keys("*:lease")
            await expire(client, lease_key)
            with pytest.raises(RunError) as abandoned:
                async with storage.lock("session"):
                    pytest.fail("Reopened abandoned process")
            assert abandoned.value.code == "conversation_recovery_required"
            (record_key,) = await client.keys("*:record")
            assert await client.hget(record_key, "owner")

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def test_cancelled_storage_body_discards_changes(redis_socket: Path) -> None:
    async def run() -> None:
        async with connected(redis_socket) as client:
            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            async with storage.lock("session") as record:
                record.state = snapshot()
            entered = asyncio.Event()

            async def hold() -> None:
                async with storage.lock("session") as record:
                    assert record.state is not None
                    record.state["items"].append({"partial": True})
                    entered.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(hold())
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            async with storage.lock("session") as record:
                assert record.state == snapshot()

    asyncio.run(asyncio.wait_for(run(), timeout=10))


def test_fresh_session_restores_context_and_rejects_future_state(
    redis_socket: Path, mock_model: Any
) -> None:
    from openai_agents.codex import Agent

    async def run() -> None:
        async with connected(redis_socket) as client:
            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            first = await Agent(
                model="test-model", instructions="Remember the selected location."
            ).run("Pick a location.", storage=storage, environment=None)
            async with connected(redis_socket) as replacement_client:
                replacement = RedisSessionStorage(replacement_client, lease_ttl_ms=60_000)
                async with Session.resume(first.session_id, storage=replacement) as session:
                    second = await session.run("Which location?")
                assert second.state.thread_id == first.state.thread_id
                assert second.session_id == first.session_id
                async with replacement.lock(first.session_id) as stored:
                    assert stored.state is not None
                    stored.state["version"] += 1
                with pytest.raises(RunError) as failure:
                    async with Session.resume(first.session_id, storage=replacement):
                        pytest.fail("Accepted unsupported snapshot version")
                assert failure.value.code == "invalid_state"

    mock_model.reply("Harbor square.")
    mock_model.reply("Harbor square again.")
    asyncio.run(run())
    assert len(mock_model.requests) == 2
    assert "Harbor square." in str(mock_model.requests[1]["input"])
    assert "Remember the selected location." in str(mock_model.requests[1])


def test_expired_turn_refuses_result_and_reopen(redis_socket: Path, mock_model: Any) -> None:
    from openai_agents.codex import Agent, function_tool

    async def run() -> None:
        async with connected(redis_socket) as client:
            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            effects: list[str] = []

            @function_tool
            async def perform() -> str:
                (lease_key,) = await client.keys("*:lease")
                await expire(client, lease_key)
                effects.append("completed")
                return "Completed external work."

            agent = Agent(model="test-model", tools=[perform])
            async with agent.session(storage=storage, environment=None) as session:
                key = session.id
                with pytest.raises(RunError) as lost:
                    await session.run("Perform the work.")
                assert lost.value.code == "conversation_owner_lost"
                assert effects == ["completed"]
            with pytest.raises(RunError) as refused:
                async with agent.session(storage=storage, session_id=key, environment=None):
                    pytest.fail("Reopened uncertain completed work")
            assert refused.value.code == "conversation_recovery_required"
            assert effects == ["completed"]

    mock_model.call("perform", {})
    mock_model.reply("Work complete.")
    asyncio.run(run())
    assert len(mock_model.requests) == 2


def test_cooperative_stop_saves_completed_context(redis_socket: Path, mock_model: Any) -> None:
    from openai_agents.codex import Agent, function_tool

    async def run() -> None:
        async with connected(redis_socket) as client:
            entered = asyncio.Event()
            cleaned = asyncio.Event()
            calls: list[str] = []

            @function_tool
            async def wait() -> str:
                calls.append("wait")
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()
                return "Unreachable."

            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            agent = Agent(model="test-model", tools=[wait])
            async with agent.session(storage=storage, environment=None) as session:
                await session.run("Remember the agreed location.")
                pending = asyncio.create_task(session.run("Wait for confirmation."))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    await asyncio.wait_for(session.cancel(), timeout=5)
                finally:
                    await session.interrupt()
                    with pytest.raises(RunError) as aborted:
                        await pending
                assert aborted.value.code == "turn_aborted"
                assert cleaned.is_set()
                saved = session.snapshot()
                assert saved is not None
                assert "Harbor square." in str(saved)
                key = session.id
            async with connected(redis_socket) as replacement_client:
                replacement = RedisSessionStorage(replacement_client, lease_ttl_ms=60_000)
                async with agent.session(
                    storage=replacement, session_id=key, environment=None
                ) as resumed:
                    assert resumed.snapshot() == saved
                    await resumed.run("Continue with the saved location.")
            assert calls == ["wait"]

    mock_model.reply("Harbor square.")
    mock_model.call("wait", {})
    mock_model.reply("Continuing with Harbor square.")
    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert "Harbor square." in str(mock_model.requests[-1]["input"])


def test_acquisition_conflict_preserves_surviving_writer(redis_socket: Path) -> None:
    async def run() -> None:
        async with connected(redis_socket) as client, connected(redis_socket) as other:
            storage = RedisSessionStorage(client, lease_ttl_ms=60_000)
            successor = RedisSessionStorage(other, lease_ttl_ms=60_000)
            start = asyncio.Event()
            entered = asyncio.Event()
            release = asyncio.Event()

            async def survive() -> None:
                await start.wait()
                async with successor.lock("session") as stored:
                    stored.state = snapshot()
                    entered.set()
                    await release.wait()

            task = asyncio.create_task(survive())
            pipe = client.pipeline()
            execute = pipe.execute

            async def competing_execute(*args: Any, **kwargs: Any) -> Any:
                start.set()
                await asyncio.wait_for(entered.wait(), timeout=5)
                return await execute(*args, **kwargs)

            try:
                with (
                    patch.object(client, "pipeline", return_value=pipe),
                    patch.object(pipe, "execute", side_effect=competing_execute) as attempted,
                    pytest.raises(RunError) as conflict,
                ):
                    async with storage.lock("session"):
                        pytest.fail("Acquired after another writer")
                assert conflict.value.code == "conversation_acquisition_failed"
                assert attempted.await_count == 1
                with pytest.raises(RunError) as busy:
                    async with storage.lock("session"):
                        pytest.fail("Discarded surviving ownership")
                assert busy.value.code == "conversation_busy"
            finally:
                start.set()
                release.set()
                await task
            async with storage.lock("session") as stored:
                assert stored.state == snapshot()

    asyncio.run(asyncio.wait_for(run(), timeout=15))
