"""Redis-backed live input with optional Pub/Sub wakeups."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from .remote import RemoteRunInputQueue

if TYPE_CHECKING:
    from redis.asyncio import Redis
else:
    Redis = Any


class RedisRunInputQueue(RemoteRunInputQueue):
    """Share live input across workers with an application-owned async Redis client.

    Install the ``redis`` extra and pass a binary client configured with bounded
    socket timeouts and ``retry=Retry(NoBackoff(), 0)``. Retrying a conditional
    write after a lost reply can hide an earlier success. Keep the client open
    until run cleanup has finished. The SDK closes its own subscriptions.

    Use a unique authorized ``run_id`` for each run, scoped to the tenant.
    Retain the hash through pauses, producer retries and recovery. Configure
    Redis persistence and eviction accordingly. The application owns retention.

    With ``notification_mode="pubsub"`` (default), allow a dedicated subscription
    connection per interruptible request in addition to ordinary commands.
    The receiver checks the header on subscription, on notifications and at
    least once per wait timeout (five seconds by default). Notifications carry
    no message text. Use ``notification_mode="polling"`` to avoid subscriptions
    and check every 0.1 seconds. Set ``poll_interval`` in seconds to override
    either timeout. Senders can wake receivers using either mode.
    """

    _COMMIT = b"""
    local head = redis.call('HGET', KEYS[1], 'head')
    if ARGV[1] == 'absent' then
        if head then return 0 end
    elseif head ~= ARGV[2] then
        return 0
    end
    local puts = {}
    local deletes = {}
    for i = 4, #ARGV, 3 do
        if ARGV[i+1] == 'delete' then
            table.insert(deletes, ARGV[i])
        else
            table.insert(puts, ARGV[i])
            table.insert(puts, ARGV[i+2])
        end
    end
    -- Redis does not roll back script writes on an ACL failure.
    if #deletes > 0 and redis.acl_check_cmd and
       not redis.acl_check_cmd('HDEL', KEYS[1], unpack(deletes)) then
        return redis.error_reply('HDEL required for input queue settlement')
    end
    redis.call('HSET', KEYS[1], unpack(puts))
    if #deletes > 0 then redis.call('HDEL', KEYS[1], unpack(deletes)) end
    if ARGV[3] == 'notify' then
        redis.pcall('PUBLISH', KEYS[1], 'steer')
    end
    return 1
    """

    def __init__(
        self,
        run_id: str,
        *,
        redis_client: Redis,
        notification_mode: Literal["pubsub", "polling"] = "pubsub",
        poll_interval: float | None = None,
    ) -> None:
        if not run_id:
            raise ValueError("run_id must not be empty.")
        if notification_mode not in ("pubsub", "polling"):
            raise ValueError("notification_mode must be 'pubsub' or 'polling'.")
        default = 5.0 if notification_mode == "pubsub" else 0.1
        super().__init__(poll_interval=default if poll_interval is None else poll_interval)
        retry = redis_client.get_retry()
        if retry is None or retry.get_retries() != 0:
            raise ValueError("Configure the Redis client with retry=Retry(NoBackoff(), 0).")
        if redis_client.get_encoder().decode_responses:
            raise ValueError("Use a binary Redis client with decode_responses=False.")
        self._client = redis_client
        self._mode = notification_mode
        # A client may otherwise replace distinct non-ASCII identifiers with the same bytes.
        self.key = b"agents:run-input:" + run_id.encode("utf-8")

    async def read_fields(self, names: Sequence[str]) -> dict[str, bytes]:
        """Read selected hash fields from the primary in a single command."""
        values = await self._client.hmget(self.key, [name.encode("utf-8") for name in names])
        result: dict[str, bytes] = {}
        for name, value in zip(names, values, strict=True):
            if value is not None:
                if not isinstance(value, bytes):
                    raise ValueError("Expected binary Redis fields.")
                result[name] = value
        return result

    async def commit(
        self, expected_head: bytes | None, changes: Mapping[str, bytes | None], *, notify: bool
    ) -> bool:
        """Atomically apply the patch and signal listeners after a steering write."""
        args: list[bytes] = [
            b"absent" if expected_head is None else b"present",
            expected_head or b"",
            b"notify" if notify else b"silent",
        ]
        for name, value in changes.items():
            args.extend(
                (name.encode("utf-8"), b"delete" if value is None else b"put", value or b"")
            )
        # Keep the Lua source independent of the client's configured text encoding.
        result: object = await self._client.execute_command(
            "EVAL", self._COMMIT, 1, self.key, *args
        )
        if result not in (0, 1):
            raise ValueError("Unexpected Redis input queue commit response.")
        return result == 1

    async def watch_changes(self) -> AsyncGenerator[None, None]:
        """Wake on subscription acknowledgments, notifications and timeout.

        Check storage after a disconnect and again when subscribed. A missed
        notification can delay interruption but cannot discard the correction.
        """
        if self._mode == "polling":
            async for change in super().watch_changes():
                yield change
            return

        from redis.exceptions import (
            ConnectionError as RedisConnectionError,
            TimeoutError as RedisTimeoutError,
        )

        while True:
            try:
                async with self._client.pubsub(ignore_subscribe_messages=False) as sub:
                    await sub.subscribe(self.key)
                    while True:
                        # A subscribe acknowledgment closes the race with the initial header read.
                        await sub.get_message(timeout=self._poll_interval)
                        yield
            except (RedisConnectionError, RedisTimeoutError):
                yield
                await asyncio.sleep(min(self._poll_interval, 0.25))
