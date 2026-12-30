"""
Example demonstrating MongoDB session memory with a shared AsyncMongoClient.

This example uses an unauthenticated local database with synthetic data on a
trusted machine only. Shared or production applications must configure their own
MongoDB client with authentication, TLS, network access controls, and credentials
loaded from a secret-backed configuration source.
See https://hub.docker.com/_/mongo for authentication setup.

In production you should create one AsyncMongoClient and pass it to all sessions
so they share the same connection pool.
"""

import asyncio
from contextlib import AsyncExitStack, suppress
from typing import Any
from uuid import uuid4

from pymongo.asynchronous.mongo_client import AsyncMongoClient
from pymongo.errors import ServerSelectionTimeoutError

from agents import Agent, Runner
from agents.extensions.memory import MongoDBSession

MONGO_URI = "mongodb://127.0.0.1:27017"
DATABASE = "agents_example"


async def main():
    agent = Agent(
        name="Assistant",
        instructions="Reply very concisely.",
    )

    stack = AsyncExitStack()
    try:
        # Share one client and clear only this run's sessions before closing it.
        client: AsyncMongoClient[Any] = await stack.enter_async_context(AsyncMongoClient(MONGO_URI))
        try:
            await client.admin.command("ping")
        except ServerSelectionTimeoutError as exc:
            raise SystemExit(
                "MongoDB is unavailable. For trusted local development only (no authentication, "
                "Docker Engine 28.0.0+), run: docker run -d -p 127.0.0.1:27017:27017 mongo"
            ) from exc

        session_a = MongoDBSession(uuid4().hex, client=client, database=DATABASE)
        session_b = MongoDBSession(uuid4().hex, client=client, database=DATABASE)
        stack.push_async_callback(session_a.clear_session)
        stack.push_async_callback(session_b.clear_session)

        # --- Session A: multi-turn conversation ---
        print("=== Session A ===")
        result = await Runner.run(
            agent, "What city is the Golden Gate Bridge in?", session=session_a
        )
        print(f"Turn 1: {result.final_output}")

        result = await Runner.run(agent, "What state is it in?", session=session_a)
        print(f"Turn 2: {result.final_output}")

        result = await Runner.run(agent, "What's the population of that state?", session=session_a)
        print(f"Turn 3: {result.final_output}")

        # --- Session B: independent conversation on the same client ---
        print("\n=== Session B ===")
        result = await Runner.run(agent, "What is the capital of France?", session=session_b)
        print(f"Turn 1: {result.final_output}")

        # Show isolation.
        a_items = await session_a.get_items()
        b_items = await session_b.get_items()
        print(f"\nSession A items: {len(a_items)}, Session B items: {len(b_items)}")
    except BaseException:
        # Try both clears and close the client even if the database went offline during the run.
        with suppress(Exception):
            await stack.aclose()
        raise
    else:
        await stack.aclose()


if __name__ == "__main__":
    # pip install "openai-agents[mongodb]"
    asyncio.run(main())
