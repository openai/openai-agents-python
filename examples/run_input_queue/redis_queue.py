"""Run a Redis consumer with Pub/Sub or --polling and separate sender processes."""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Literal
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from agents.run_input_queue.redis import RedisRunInputQueue

from ._scenario import check_storage, demo, send


async def main() -> None:
    async with Redis.from_url(
        os.getenv("QUEUE_REDIS_URL", "redis://127.0.0.1:6379"),
        decode_responses=False,
        socket_timeout=5,
        retry=Retry(NoBackoff(), 0),
    ) as client:
        if len(sys.argv) == 3:
            await send(RedisRunInputQueue(sys.argv[1], redis_client=client), sys.argv[2])
            return

        mode: Literal["polling", "pubsub"] = "polling" if "--polling" in sys.argv else "pubsub"
        probe = RedisRunInputQueue(uuid4().hex, redis_client=client)
        try:
            await check_storage(probe, RedisRunInputQueue(uuid4().hex, redis_client=client))
        finally:
            await client.delete(probe.key)
        delivery = "Pub/Sub" if mode == "pubsub" else "polling"
        print(f"RedisRunInputQueue | separate sender processes | {delivery}")
        for streamed in (False, True):
            run_id = uuid4().hex
            queue = RedisRunInputQueue(run_id, redis_client=client, notification_mode=mode)
            sender = ("examples.run_input_queue.redis_queue", run_id)
            try:
                await asyncio.wait_for(demo(queue, streamed, sender), 30)
            finally:
                await client.delete(queue.key)


if __name__ == "__main__":
    asyncio.run(main())
