"""Redis-powered Session backend.

Usage::

    from agents.extensions.memory import RedisSession

    # Create from Redis URL
    session = RedisSession.from_url(
        session_id="user-123",
        url="redis://localhost:6379/0",
    )

    # Or pass an existing Redis client that your application already manages
    session = RedisSession(
        session_id="user-123",
        redis_client=my_redis_client,
    )

    await Runner.run(agent, "Hello", session=session)
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from ._optional_imports import raise_optional_dependency_error

try:
    import redis.asyncio as redis
    import redis.asyncio.connection as redis_connection
    from redis.asyncio import BlockingConnectionPool, Redis
    from redis.asyncio.cluster import RedisCluster
    from redis.event import AsyncAfterConnectionReleasedEvent
    from redis.exceptions import ConnectionError as RedisConnectionError, ResponseError, WatchError
except ImportError as e:
    raise_optional_dependency_error(
        "RedisSession",
        dependency_name="redis",
        extra_name="redis",
        cause=e,
    )

from ...items import TResponseInputItem
from ...memory.session import SessionABC, _CompactionSnapshot
from ...memory.session_settings import (
    SessionSettings,
    coerce_session_settings,
    resolve_session_limit,
)
from ...memory.sqlite_session import _await_mutation

_redis_connection_api: Any = redis_connection


@dataclass
class _PipelineAttemptOutcome:
    committed: bool
    retryable_watch_conflict: bool
    operation_error: BaseException | None
    cleanup_error: BaseException | None
    settled: bool
    stale: bool = False
    snapshot: tuple[int, list[Any]] | None = None


class _PipelineConnectionPool:
    """Track one pipeline's connection release without changing the shared pool."""

    def __init__(self, pool: Any):
        self._pool = pool
        self.connection: Any | None = None
        self.release_started = False
        self.release_completed = False
        self._checkout_recorded_used = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)

    async def get_connection(self, *args: Any, **kwargs: Any) -> Any:
        """Retain an acquired identity before validating it for pipeline use."""
        del args, kwargs

        async def acquire() -> Any:
            if isinstance(self._pool, BlockingConnectionPool):
                start_time_acquired = time.monotonic()
                has_timing_observability = all(
                    hasattr(_redis_connection_api, name)
                    for name in (
                        "get_pool_name",
                        "record_connection_create_time",
                        "record_connection_wait_time",
                    )
                )
                try:
                    async with self._pool._condition:
                        await asyncio.wait_for(
                            self._pool._condition.wait_for(self._pool.can_get_connection),
                            timeout=self._pool.timeout,
                        )
                        maybe_pool_lock = getattr(self._pool, "_maybe_pool_lock", None)
                        if has_timing_observability:
                            connections_before = len(self._pool._available_connections) + len(
                                self._pool._in_use_connections
                            )
                            start_time_created = time.monotonic()
                        if maybe_pool_lock is None:
                            connection = self._pool.get_available_connection()
                            self.connection = connection
                        else:
                            async with maybe_pool_lock():
                                connection = self._pool.get_available_connection()
                                self.connection = connection
                        if has_timing_observability:
                            connections_after = len(self._pool._available_connections) + len(
                                self._pool._in_use_connections
                            )
                            is_created = connections_after > connections_before
                except asyncio.TimeoutError as exc:
                    raise RedisConnectionError("No connection available.") from exc
                await self._pool.ensure_connection(connection)
                if has_timing_observability:
                    if is_created:
                        await _redis_connection_api.record_connection_create_time(
                            connection_pool=self._pool,
                            duration_seconds=time.monotonic() - start_time_created,
                        )
                    await _redis_connection_api.record_connection_wait_time(
                        pool_name=_redis_connection_api.get_pool_name(self._pool),
                        duration_seconds=time.monotonic() - start_time_acquired,
                    )
                return connection

            has_observability = hasattr(_redis_connection_api, "record_connection_count")
            async with self._pool._lock:
                if has_observability:
                    connections_before = len(self._pool._available_connections) + len(
                        self._pool._in_use_connections
                    )
                    start_time_created = time.monotonic()
                connection = self._pool.get_available_connection()
                self.connection = connection
                if has_observability:
                    connections_after = len(self._pool._available_connections) + len(
                        self._pool._in_use_connections
                    )
                    is_created = connections_after > connections_before
                else:
                    await self._pool.ensure_connection(connection)
                    return connection

            pool_name = _redis_connection_api.get_pool_name(self._pool)
            if is_created:
                await _redis_connection_api.record_connection_count(
                    pool_name=pool_name,
                    connection_state=_redis_connection_api.ConnectionState.USED,
                    counter=1,
                )
            else:
                await _redis_connection_api.record_connection_count(
                    pool_name=pool_name,
                    connection_state=_redis_connection_api.ConnectionState.IDLE,
                    counter=-1,
                )
                await _redis_connection_api.record_connection_count(
                    pool_name=pool_name,
                    connection_state=_redis_connection_api.ConnectionState.USED,
                    counter=1,
                )
            self._checkout_recorded_used = True
            await self._pool.ensure_connection(connection)
            if is_created:
                await _redis_connection_api.record_connection_create_time(
                    connection_pool=self._pool,
                    duration_seconds=time.monotonic() - start_time_created,
                )
            return connection

        acquisition = asyncio.create_task(acquire())
        cancellation: asyncio.CancelledError | None = None
        while not acquisition.done():
            try:
                await asyncio.wait({acquisition})
            except asyncio.CancelledError as exc:
                if cancellation is None:
                    cancellation = exc
                if self.connection is None:
                    acquisition.cancel()

        try:
            connection = acquisition.result()
        except BaseException:
            if cancellation is not None:
                raise cancellation from None
            raise
        if cancellation is not None:
            raise cancellation from None
        return connection

    async def record_discard(self) -> None:
        """Balance supported pool observability when a checked-out connection is removed."""
        if not self._checkout_recorded_used:
            return
        await _redis_connection_api.record_connection_count(
            pool_name=_redis_connection_api.get_pool_name(self._pool),
            connection_state=_redis_connection_api.ConnectionState.USED,
            counter=-1,
        )
        self._checkout_recorded_used = False

    async def notify_capacity_available(self) -> None:
        if isinstance(self._pool, BlockingConnectionPool):
            async with self._pool._condition:
                self._pool._condition.notify()

    def _install_release_transfer_listener(self, connection: Any) -> Any:
        """Mark the exact point where redis-py exposes an identity for reuse."""
        owner = self

        class ReleaseTransferListener:
            async def listen(self, event: Any) -> None:
                if event.connection is connection:
                    owner.release_completed = True
                    owner._checkout_recorded_used = False

        listener = ReleaseTransferListener()
        dispatcher = self._pool._event_dispatcher
        with dispatcher._lock:
            listeners = dispatcher._event_listeners_mapping.get(
                AsyncAfterConnectionReleasedEvent, []
            )
            dispatcher._event_listeners_mapping[AsyncAfterConnectionReleasedEvent] = [
                listener,
                *listeners,
            ]
        return listener

    def _remove_release_transfer_listener(self, listener: Any) -> None:
        dispatcher = self._pool._event_dispatcher
        with dispatcher._lock:
            listeners = dispatcher._event_listeners_mapping.get(
                AsyncAfterConnectionReleasedEvent, []
            )
            dispatcher._event_listeners_mapping[AsyncAfterConnectionReleasedEvent] = [
                current for current in listeners if current is not listener
            ]

    async def release(self, connection: Any) -> None:
        self.connection = connection
        self.release_started = True
        was_in_use = connection in self._pool._in_use_connections
        if was_in_use:
            try:
                if connection.should_reconnect():
                    # Let Pipeline.reset() finish clearing its local state, then
                    # let _finish_pipeline() detach this retained identity without
                    # exposing it to shared-pool release listeners.
                    return
            except BaseException:
                pass
        transfer_listener = self._install_release_transfer_listener(connection)
        try:
            await self._pool.release(connection)
        except BaseException:
            if self.release_completed and connection in self._pool._available_connections:
                await self.notify_capacity_available()
            raise
        else:
            self.release_completed = True
            self._checkout_recorded_used = False
        finally:
            self._remove_release_transfer_listener(transfer_listener)


async def _finish_pipeline(
    pipe: Any,
    connection_pool: _PipelineConnectionPool,
    *,
    discard_connection: bool = False,
) -> tuple[BaseException | None, bool, Any | None]:
    """Reset a pipeline and prove whether its connection left pipeline ownership."""
    if connection_pool.release_completed:
        pipe.connection = None
        return None, True, None

    reset_error: BaseException | None = None
    if not connection_pool.release_started and not discard_connection:
        try:
            await pipe.reset()
        except BaseException as exc:
            reset_error = exc

    if connection_pool.release_completed:
        pipe.connection = None
        return reset_error, True, None

    connection = connection_pool.connection or getattr(pipe, "connection", None)
    if connection is None:
        return reset_error, True, None

    # Any retained identity at this point has no proven pool transfer. Detach it
    # directly instead of starting or repeating a shared-pool release whose
    # listeners could reborrow the identity before reporting a failure.
    connection_pool._pool._in_use_connections.discard(connection)
    while connection in connection_pool._pool._available_connections:
        connection_pool._pool._available_connections.remove(connection)
    metrics_error: BaseException | None = None
    try:
        await connection_pool.record_discard()
    except BaseException as exc:
        metrics_error = exc
    try:
        connection._close()
    except BaseException as close_error:
        pipe.connection = None
        connection_pool.release_completed = True
        await connection_pool.notify_capacity_available()
        return close_error, True, connection
    if metrics_error is not None:
        pipe.connection = None
        connection_pool.release_completed = True
        await connection_pool.notify_capacity_available()
        return metrics_error, True, None
    await connection_pool.notify_capacity_available()
    pipe.connection = None
    connection_pool.release_completed = True
    return reset_error, True, None


async def _await_pipeline_attempt(
    attempt: asyncio.Task[_PipelineAttemptOutcome],
    completion_owned: asyncio.Event,
) -> tuple[_PipelineAttemptOutcome, asyncio.CancelledError | None]:
    """Wait for an attempt while preserving only caller-originated cancellation."""
    cancellation: asyncio.CancelledError | None = None
    attempt_cancelled = False

    while not attempt.done():
        try:
            await asyncio.wait({attempt})
        except asyncio.CancelledError as exc:
            if cancellation is None:
                cancellation = exc
            if not completion_owned.is_set() and not attempt_cancelled:
                attempt.cancel()
                attempt_cancelled = True

    try:
        outcome = attempt.result()
    except BaseException:
        if cancellation is not None:
            raise cancellation from None
        raise
    return outcome, cancellation


class RedisSession(SessionABC):
    """Redis implementation of [`Session`][agents.memory.session.Session]."""

    session_settings: SessionSettings | None = None

    def __init__(
        self,
        session_id: str,
        *,
        redis_client: Redis | RedisCluster,
        key_prefix: str = "agents:session",
        ttl: int | None = None,
        session_settings: SessionSettings | dict[str, Any] | None = None,
    ):
        """Initializes a new RedisSession.

        Args:
            session_id (str): Unique identifier for the conversation.
            redis_client (Redis | RedisCluster): A pre-configured Redis async client.
                RedisCluster clients support reading and popping history, but built-in
                append, clear, and compaction replacement require standalone Redis.
                Subclasses may provide their own cluster-compatible write methods.
            key_prefix (str, optional): Prefix for Redis keys to avoid collisions.
                Defaults to "agents:session".
            ttl (int | None, optional): Time-to-live in seconds for session data.
                If None, data persists indefinitely. Values outside Redis's supported expiration
                range raise ValueError when adding items. Defaults to None.
            session_settings (SessionSettings | None): Session configuration settings including
                default limit for retrieving items. If None, uses default SessionSettings().
        """
        self.session_id = session_id
        self.session_settings = (
            coerce_session_settings(session_settings)
            if session_settings is not None
            else SessionSettings()
        )
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._ttl = ttl
        self._lock = asyncio.Lock()
        self._owns_client = False  # Track if we own the Redis client
        self._closed = False
        self._client_released = False
        self._detached_connections: set[Any] = set()

        # Redis key patterns
        self._session_key = f"{self._key_prefix}:{self.session_id}"
        self._messages_key = f"{self._session_key}:messages"
        self._counter_key = f"{self._session_key}:counter"

    @classmethod
    def from_url(
        cls,
        session_id: str,
        *,
        url: str,
        redis_kwargs: dict[str, Any] | None = None,
        session_settings: SessionSettings | dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> RedisSession:
        """Create a session from a Redis URL string.

        Args:
            session_id (str): Conversation ID.
            url (str): Redis URL, e.g. "redis://localhost:6379/0" or "rediss://host:6380".
            redis_kwargs (dict[str, Any] | None): Additional keyword arguments forwarded to
                redis.asyncio.from_url.
            session_settings (SessionSettings | None): Session configuration settings including
                default limit for retrieving items. If None, uses default SessionSettings().
            **kwargs: Additional keyword arguments forwarded to the main constructor
                (e.g., key_prefix, ttl, etc.).

        Returns:
            RedisSession: An instance of RedisSession connected to the specified Redis server.
        """
        redis_kwargs = redis_kwargs or {}

        redis_client = redis.from_url(url, **redis_kwargs)
        session = cls(
            session_id,
            redis_client=redis_client,
            session_settings=session_settings,
            **kwargs,
        )
        session._owns_client = True  # We created the client, so we own it
        return session

    async def _serialize_item(self, item: TResponseInputItem) -> str:
        """Serialize an item to JSON string. Can be overridden by subclasses."""
        return json.dumps(item, separators=(",", ":"))

    async def _deserialize_item(self, item: str) -> TResponseInputItem:
        """Deserialize a JSON string to an item. Can be overridden by subclasses."""
        return json.loads(item)  # type: ignore[no-any-return]  # json.loads returns Any but we know the structure

    async def _get_next_id(self) -> int:
        """Get the next message ID using Redis INCR for atomic increment."""
        result = await self._redis.incr(self._counter_key)
        return int(result)

    # ------------------------------------------------------------------
    # Session protocol implementation
    # ------------------------------------------------------------------

    def _check_not_closed(self) -> None:
        """Raise if the session has already been closed."""
        if self._closed:
            raise RuntimeError("RedisSession is closed")

    @staticmethod
    def _key_type_name(key_type: Any) -> str:
        """Normalize Redis TYPE responses from bytes and decoded clients."""
        if isinstance(key_type, bytes):
            return key_type.decode("utf-8")
        return str(key_type)

    async def _mutate_items_attempt(
        self,
        pipe: Any,
        keys: tuple[str, str, str],
        serialized_items: list[str] | None,
        completion_owned: asyncio.Event,
        replace: bool = False,
        snapshot_limit: int | None = None,
        expected_snapshot: tuple[int, list[Any]] | None = None,
        suffix_count: int | None = None,
    ) -> _PipelineAttemptOutcome:
        """Run one watched history operation and finish its pipeline."""
        committed = False
        stale = False
        snapshot = None
        retryable_watch_conflict = False
        operation_error: BaseException | None = None
        discard_connection = False
        batch_response_index: int | None = None
        raise_first_error = pipe.raise_first_error
        parse_response = pipe.parse_response
        raw_connection_pool = pipe.connection_pool
        connection_pool = _PipelineConnectionPool(raw_connection_pool)
        pipe.connection_pool = connection_pool

        def raise_first_error_and_mark(*args: Any, **kwargs: Any) -> Any:
            nonlocal committed
            response = args[1] if len(args) > 1 else kwargs.get("response")
            if (
                batch_response_index is not None
                and isinstance(response, list)
                and batch_response_index < len(response)
                and not isinstance(response[batch_response_index], BaseException)
            ):
                committed = True
            result = raise_first_error(*args, **kwargs)
            committed = True
            return result

        parsed_transaction_responses = 0
        exec_response_position = 0

        async def parse_response_and_classify(*args: Any, **kwargs: Any) -> Any:
            nonlocal parsed_transaction_responses, retryable_watch_conflict
            response_position = parsed_transaction_responses
            parsed_transaction_responses += 1
            response = await parse_response(*args, **kwargs)
            if response_position == exec_response_position and response is None:
                retryable_watch_conflict = True
            return response

        try:
            try:
                await pipe.watch(*keys)
                session_key_type = self._key_type_name(await pipe.type(self._session_key))
                messages_key_type = self._key_type_name(await pipe.type(self._messages_key))
                if session_key_type not in ("none", "hash"):
                    raise ResponseError("WRONGTYPE session metadata key must contain a hash")
                if messages_key_type not in ("none", "list"):
                    raise ResponseError("WRONGTYPE session messages key must contain a list")
                # Legacy key names can overlap across session IDs. Check every
                # key we will delete or expire under WATCH, before side effects.
                if serialized_items is None or replace or self._ttl is not None:
                    counter_key_type = self._key_type_name(await pipe.type(self._counter_key))
                    if counter_key_type not in ("none", "string"):
                        raise ResponseError("WRONGTYPE session counter key must contain a string")

                if expected_snapshot is not None:
                    expected_length, expected_rows = expected_snapshot
                    current_length = await pipe.llen(self._messages_key)
                    current_rows = (
                        await pipe.lrange(self._messages_key, -len(expected_rows), -1)
                        if expected_rows
                        else []
                    )
                    stale = current_length != expected_length or current_rows != expected_rows

                if snapshot_limit is not None:
                    pipe.multi()
                    pipe.llen(self._messages_key)
                    pipe.lrange(self._messages_key, -snapshot_limit, -1)
                    pipe.raise_first_error = raise_first_error_and_mark
                    exec_response_position = len(pipe.command_stack) + 1
                    pipe.parse_response = parse_response_and_classify
                    completion_owned.set()
                    result = await pipe.execute()
                    snapshot = (int(result[0]), result[1])
                    committed = True
                elif not stale:
                    if serialized_items is None or self._ttl is None:
                        now = str(int(time.time()))
                        expiration_time_ms = None
                    else:
                        server_seconds, server_microseconds = await pipe.time()
                        now = str(int(server_seconds))
                        expiration_time_ms = (
                            int(server_seconds) * 1000
                            + int(server_microseconds) // 1000
                            + self._ttl * 1000
                        )
                        min_int64 = -(2**63)
                        max_int64 = 2**63 - 1
                        if not min_int64 <= expiration_time_ms <= max_int64:
                            raise ValueError("ttl is outside Redis's supported expiration range")

                    pipe.multi()
                    if serialized_items is None or (replace and not serialized_items):
                        batch_response_index = len(pipe.command_stack)
                        pipe.delete(*keys)
                    else:
                        if replace:
                            pipe.delete(*keys)
                        elif suffix_count is not None:
                            batch_response_index = len(pipe.command_stack)
                            pipe.ltrim(self._messages_key, 0, -suffix_count - 1)
                        pipe.hset(self._session_key, "session_id", self.session_id)
                        pipe.hsetnx(self._session_key, "created_at", now)
                        if serialized_items:
                            batch_response_index = len(pipe.command_stack)
                            pipe.rpush(self._messages_key, *serialized_items)
                        pipe.hset(self._session_key, "updated_at", now)
                        if expiration_time_ms is not None:
                            for key in keys:
                                pipe.pexpireat(key, expiration_time_ms)

                    pipe.raise_first_error = raise_first_error_and_mark
                    exec_response_position = len(pipe.command_stack) + 1
                    pipe.parse_response = parse_response_and_classify
                    completion_owned.set()
                    await pipe.execute()
                    committed = True
            except WatchError as exc:
                operation_error = exc
            except BaseException as exc:
                operation_error = exc
                if isinstance(exc, asyncio.CancelledError) and not completion_owned.is_set():
                    # An immediate WATCH command may have been sent without its
                    # response being consumed. Never return that connection to
                    # shared pool reuse or invoke release listeners with it.
                    discard_connection = True
        finally:
            completion_owned.set()
            pipe.raise_first_error = raise_first_error
            pipe.parse_response = parse_response
            cleanup_error, settled, detached_connection = await _finish_pipeline(
                pipe,
                connection_pool,
                discard_connection=discard_connection,
            )
            if detached_connection is not None:
                self._detached_connections.add(detached_connection)
            pipe.connection_pool = raw_connection_pool

        return _PipelineAttemptOutcome(
            committed=committed,
            retryable_watch_conflict=retryable_watch_conflict,
            operation_error=operation_error,
            cleanup_error=cleanup_error,
            settled=settled,
            stale=stale,
            snapshot=snapshot,
        )

    async def _mutate_items(
        self,
        serialized_items: list[str] | None,
        *,
        replace: bool = False,
        snapshot_limit: int | None = None,
        expected_snapshot: tuple[int, list[Any]] | None = None,
        suffix_count: int | None = None,
    ) -> tuple[int, list[Any]] | bool | None:
        """Atomically read or mutate history after validating key types."""
        if isinstance(self._redis, RedisCluster):
            raise TypeError(
                "RedisSession does not support transactions with RedisCluster clients. "
                "Use redis.asyncio.Redis connected to a standalone Redis server, "
                "or implement a custom Session backend for Redis Cluster."
            )
        keys = (self._session_key, self._messages_key, self._counter_key)
        while True:
            pipe = self._redis.pipeline()
            completion_owned = asyncio.Event()
            attempt = asyncio.create_task(
                self._mutate_items_attempt(
                    pipe,
                    keys,
                    serialized_items,
                    completion_owned,
                    replace=replace,
                    snapshot_limit=snapshot_limit,
                    expected_snapshot=expected_snapshot,
                    suffix_count=suffix_count,
                )
            )
            outcome, cancellation = await _await_pipeline_attempt(attempt, completion_owned)

            if not outcome.settled:
                if outcome.cleanup_error is not None:
                    raise outcome.cleanup_error
                raise RuntimeError("Redis pipeline cleanup did not settle its connection")
            if outcome.committed:
                if cancellation is not None:
                    raise cancellation
                if snapshot_limit is not None:
                    if outcome.snapshot is None:
                        if outcome.operation_error is not None:
                            raise outcome.operation_error
                        raise RuntimeError("Redis snapshot transaction returned no history")
                    return outcome.snapshot
                return True
            if cancellation is not None:
                raise cancellation
            if outcome.cleanup_error is not None:
                raise outcome.cleanup_error
            if outcome.stale:
                return False
            if outcome.retryable_watch_conflict:
                continue
            if outcome.operation_error is not None:
                raise outcome.operation_error
            return None

    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        """Retrieve the conversation history for this session.

        Args:
            limit: Maximum number of items to retrieve. If None, uses session_settings.limit.
                   When specified, returns the latest N items in chronological order.

        Returns:
            List of input items representing the conversation history
        """
        history_window = self._take_history_window()
        session_limit = resolve_session_limit(limit, self.session_settings)
        if history_window is not None:
            history_window.limit = session_limit

        async def _decode_messages(raw_messages: list[Any]) -> list[TResponseInputItem]:
            items: list[TResponseInputItem] = []
            for raw_msg in raw_messages:
                try:
                    # Handle both bytes (default) and str (decode_responses=True) Redis clients
                    if isinstance(raw_msg, bytes):
                        msg_str = raw_msg.decode("utf-8")
                    else:
                        msg_str = raw_msg  # Already a string
                    item = await self._deserialize_item(msg_str)
                    if item is not None:
                        items.append(item)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    # Skip corrupted messages
                    continue
            return items

        async with self._lock:
            self._check_not_closed()
            if session_limit is None:
                # Get all messages in chronological order
                raw_messages = await self._redis.lrange(self._messages_key, 0, -1)
                return await _decode_messages(raw_messages)

            if session_limit <= 0:
                return []

            # Get the latest N messages (Redis list is ordered chronologically)
            # Use negative indices to get from the end - Redis uses -N to -1 for last N items.
            # Expand the fetch window when corrupt messages sit among the newest entries so
            # limit counts valid conversation items, matching pop_item and the other backends.
            window = session_limit
            while True:
                raw_messages = await self._redis.lrange(self._messages_key, -window, -1)
                items = await _decode_messages(raw_messages)
                if len(items) >= session_limit:
                    return items[-session_limit:]
                if len(raw_messages) < window:
                    return items
                window *= 2

    _windowed_get_items = get_items

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        """Add new items to the conversation history.

        Args:
            items: List of input items to add to the history
        """
        self._check_not_closed()
        if not items:
            return

        async with self._lock:
            self._check_not_closed()
            serialized_items = []
            for item in items:
                serialized = await self._serialize_item(item)
                serialized_items.append(serialized)

            await self._mutate_items(serialized_items)

    async def _get_compaction_snapshot(
        self,
        limit: int,
        *,
        prune_prefix: Callable[[TResponseInputItem], bool] | None = None,
        rollback_limit: int | None = None,
    ) -> _CompactionSnapshot | None:
        # Keep subclass transforms and indexes on their existing Session methods.
        if type(self) is not RedisSession:
            return None
        # Redis TTL applies to whole keys. Do not infer authority to prune older
        # rows from an adapter's logical view; only replace the selected suffix.
        del prune_prefix
        async with self._lock:
            self._check_not_closed()
            result = await self._mutate_items([], snapshot_limit=limit)
        assert isinstance(result, tuple)
        total_length, raw_rows = result
        # An encrypted scan may read fewer rows than the rollback threshold.
        # Check the count from the same transaction, including concurrent appends.
        if rollback_limit is not None and total_length >= rollback_limit:
            raise ValueError("Compaction history exceeds max_rollback_items; history was retained")
        complete = total_length == len(raw_rows)
        try:
            items = [await self._deserialize_item(row) for row in raw_rows]
        except (json.JSONDecodeError, UnicodeDecodeError):
            # A snapshot that cannot be verified must not select legacy clear/add.
            items = []
            complete = False

        async def replace_suffix(start: int, output: list[TResponseInputItem]) -> bool:
            if not 0 <= start <= len(raw_rows):
                return False
            replace_all = complete and start == 0
            count = len(raw_rows) - start
            if not replace_all and count == 0:
                return False
            async with self._lock:
                self._check_not_closed()
                serialized = [await self._serialize_item(item) for item in output]
                return bool(
                    await self._mutate_items(
                        serialized,
                        replace=replace_all,
                        expected_snapshot=result,
                        suffix_count=None if replace_all else count,
                    )
                )

        return _CompactionSnapshot(items, complete, replace_suffix)

    async def _get_manual_compaction_snapshot(
        self,
        limit: int,
        *,
        prune_prefix: Callable[[TResponseInputItem], bool] | None = None,
        scan_limit: int | None = None,
    ) -> _CompactionSnapshot | None:
        return await self._get_compaction_snapshot(
            limit if scan_limit is None else min(limit, scan_limit),
            prune_prefix=prune_prefix,
            rollback_limit=limit,
        )

    async def _atomic_replace_items(self, items: list[TResponseInputItem]) -> bool:
        """Replace history in one transaction; return False for subclass-owned storage.

        An application-process exit leaves the old or new history, rather than a
        clear/add gap. This does not check whether the compaction input is stale.
        """
        # Subclasses may transform get/add items or maintain additional indexes.
        # Like SQLite's snapshot hook, inherited replacement must not bypass them.
        if type(self) is not RedisSession:
            return False
        async with self._lock:
            self._check_not_closed()
            serialized_items = [await self._serialize_item(item) for item in items]
            await self._mutate_items(serialized_items, replace=True)
        return True

    async def pop_item(self) -> TResponseInputItem | None:
        """Remove and return the most recent item from the session.

        Returns:
            The most recent item if it exists, None if the session is empty
        """
        async with self._lock:
            self._check_not_closed()
            return await _await_mutation(self._pop_item_locked())

    async def _pop_item_locked(self) -> TResponseInputItem | None:
        """Claim one item while the caller retains the session lock."""
        while True:
            # Without a count, RPOP returns one item rather than a list of items.
            raw_msg = cast("bytes | str | None", await self._redis.rpop(self._messages_key))

            if raw_msg is None:
                return None

            try:
                # Handle both bytes (default) and str (decode_responses=True) Redis clients
                if isinstance(raw_msg, bytes):
                    msg_str = raw_msg.decode("utf-8")
                else:
                    msg_str = raw_msg  # Already a string
                return await self._deserialize_item(msg_str)
            except (json.JSONDecodeError, UnicodeDecodeError):
                # Drop corrupted messages and keep looking for a valid item.
                continue

    async def clear_session(self) -> None:
        """Clear this session, rejecting keys occupied by another Redis data type.

        A conflicting session ID can share a legacy key with another session.
        In that case, raises Redis ResponseError without deleting any keys.
        """
        async with self._lock:
            self._check_not_closed()
            await _await_mutation(self._clear_session_locked())

    async def _clear_session_locked(self) -> None:
        """Delete all session keys while the caller retains the session lock."""
        await self._mutate_items(None)

    async def close(self) -> None:
        """Close the Redis connection.

        Only closes the connection if this session owns the Redis client
        (i.e., created via from_url). In that case the session becomes terminal
        and subsequent operations raise RuntimeError. If the client was injected
        externally, the caller is responsible for managing its lifecycle and
        this is a no-op.

        The session is terminal from the first close attempt. If releasing the
        client fails or is cancelled, operations still raise and a later close()
        retries the unfinished cleanup. Once the client is released, repeated and
        concurrent calls are safe no-ops.
        """
        async with self._lock:
            detached_error: BaseException | None = None
            for connection in tuple(self._detached_connections):
                try:
                    connection._close()
                except BaseException as exc:
                    if detached_error is None:
                        detached_error = exc
                else:
                    self._detached_connections.discard(connection)

            if not self._owns_client:
                if detached_error is not None:
                    raise detached_error
                return
            self._closed = True
            if not self._client_released:
                await self._redis.aclose()
                self._client_released = True
            if detached_error is not None:
                raise detached_error

    async def ping(self) -> bool:
        """Test Redis connectivity.

        Returns:
            True if Redis is reachable, False otherwise.

        Raises:
            RuntimeError: If the session owns its client and has been closed.
        """
        async with self._lock:
            # Checked outside the try block; the except clause below would swallow it.
            self._check_not_closed()
            try:
                await self._redis.ping()
                return True
            except Exception:
                return False
