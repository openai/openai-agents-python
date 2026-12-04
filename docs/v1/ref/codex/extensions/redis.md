---
released: true
---

Pass a `RedisSessionStorage` instance as `storage=` to [reopen a session by ID](../../../sessions.md#reopen-a-session-with-sqlite) as in the SQLite example. Close the Redis client with `await client.aclose()` when you finish using it.

::: openai_agents.codex.extensions.redis
