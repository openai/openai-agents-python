"""Redis snapshots with watched transactions and refusal of abandoned ownership."""

import hashlib
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

try:
    from redis.asyncio import Redis
    from redis.asyncio.client import Pipeline
    from redis.exceptions import WatchError
except ImportError as error:
    raise ImportError("RedisSessionStorage requires the SDK redis extra (redis>=7).") from error

from openai_agents.codex.errors import RunError
from openai_agents.codex.result import ConversationState
from openai_agents.codex.store import StoredConversation, _busy, _validate_id

__all__ = ["RedisSessionStorage"]


async def _read_record(
    pipe: Pipeline, keys: tuple[str, str], conversation_id: str
) -> StoredConversation:
    try:
        fields: dict[str | bytes, str | bytes] = await cast(Any, pipe.hgetall(keys[0]))
        owner = fields.get("owner", fields.get(b"owner"))
        payload = fields.get("snapshot", fields.get(b"snapshot"))
        lease = await pipe.get(keys[1])
        if owner not in (None, "", b""):
            if owner == lease:
                raise _busy(conversation_id)
            raise RunError(
                "Unfinished owner; reconciliation required before session recovery",
                code="conversation_recovery_required",
            )
        if lease is not None or (fields and payload is None):
            raise RunError("Invalid Redis ownership record", code="invalid_state")
        return StoredConversation(
            ConversationState.from_json(payload) if payload is not None else None
        )
    except (ValueError, RecursionError):
        # Both the Redis decoder and the JSON parser can retain the entire payload.
        pass
    raise ValueError("Invalid Redis conversation snapshot")


class RedisSessionStorage:
    """Caller-owned redis.asyncio.Redis client, using the optional redis extra.

    Usage: ``RedisSessionStorage(client, lease_ttl_ms=300_000)`` as ``storage=``
    for ``agent.session()`` or ``Session.resume()``. Client configuration:
    ``Redis(..., retry=Retry(NoBackoff(), 0))`` from ``redis.asyncio.retry`` and
    ``redis.backoff``. Client retry settings must remain disabled throughout use.
    Redis server 7+ with WATCH support for key expiry; no RedisCluster client.

    Snapshots and owner markers have no expiry; only the lease has a TTL.
    The TTL bounds each storage lock, including a whole turn. No renewal,
    native interruption on expiry, automatic transaction retries, or client closing.
    An expired owner cannot save or unlock. Its durable marker prevents every
    successor from reopening stale state. Process replacement supports clean
    checkpoints, not abandoned active turns. No automatic marker removal or
    recovery without application and native execution reconciliation.

    An authoritative primary, durable records, and no eviction of these keys
    are deployment prerequisites. Lost writes during Redis failover or key
    removal invalidate ownership guarantees. Exceptional context exit discards
    changes per the storage protocol; rollback alone provides no proof about
    external effects. An unconfirmed EXEC response propagates without replay.
    """

    def __init__(
        self,
        client: Redis,
        *,
        lease_ttl_ms: int,
        namespace: str = "agents_codex_sessions",
    ) -> None:
        if type(lease_ttl_ms) is not int or lease_ttl_ms <= 0:
            raise ValueError("Expected a positive lease TTL in milliseconds")
        if not isinstance(namespace, str) or not namespace.strip() or set(namespace) & {"{", "}"}:
            raise ValueError("Expected a non-empty Redis namespace without braces")
        retry = client.get_retry()
        if retry is None or retry.get_retries() != 0:
            raise ValueError("Disable Redis client retries with Retry(NoBackoff(), 0)")
        self._client = client
        self._ttl = lease_ttl_ms
        self._namespace = namespace

    @asynccontextmanager
    async def lock(self, conversation_id: str) -> AsyncIterator[StoredConversation]:
        """Exclusive snapshot access; explicit refusal of busy or abandoned owners."""
        _validate_id(conversation_id)
        digest = hashlib.sha256(conversation_id.encode()).hexdigest()
        prefix = f"{self._namespace}:{{{digest}}}"
        keys = (f"{prefix}:record", f"{prefix}:lease")
        token = secrets.token_hex(32)
        try:
            async with self._client.pipeline(transaction=True) as pipe:
                await pipe.watch(*keys)
                record = await _read_record(pipe, keys, conversation_id)
                pipe.multi()  # type: ignore[no-untyped-call]
                pipe.hset(keys[0], "owner", token)
                pipe.set(keys[1], token, px=self._ttl)
                await pipe.execute()
        except WatchError as error:
            raise RunError(
                "Redis acquisition failed or unconfirmed; no automatic retry",
                code="conversation_acquisition_failed",
            ) from error

        try:
            yield record
            snapshot = record.state.to_json() if record.state is not None else None
        except BaseException as failure:
            try:
                await self._finish(keys, token, None)
            except Exception as cleanup:
                raise failure from cleanup
            raise
        else:
            # An uncertain commit response must never trigger another transaction.
            await self._finish(keys, token, snapshot)

    async def _finish(self, keys: tuple[str, str], token: str, snapshot: str | None) -> None:
        try:
            async with self._client.pipeline(transaction=True) as pipe:
                await pipe.watch(*keys)
                owner: str | bytes | None = await cast(Any, pipe.hget(keys[0], "owner"))
                lease = await pipe.get(keys[1])
                if owner not in (token, token.encode()) or lease != owner:
                    raise RunError(
                        "Conversation ownership lost; snapshot not committed",
                        code="conversation_owner_lost",
                    )
                pipe.multi()  # type: ignore[no-untyped-call]
                if snapshot is not None:
                    # Save the snapshot and clear its owner in one hash update.
                    pipe.hset(keys[0], mapping={"snapshot": snapshot, "owner": ""})
                else:
                    pipe.hdel(keys[0], "owner")
                pipe.delete(keys[1])
                await pipe.execute()
        except WatchError as error:
            raise RunError(
                "Redis commit or unlock failed or unconfirmed; reconciliation required",
                code="conversation_commit_failed",
            ) from error
