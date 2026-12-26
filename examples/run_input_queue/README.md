# Send input to a running agent

Run these modules from the repository root. Each uses a scripted model, disables tracing and needs no OpenAI credentials.

```sh
uv run python -m examples.run_input_queue.local
uv run python -m examples.run_input_queue.sqlite_queue
uv run --extra redis python -m examples.run_input_queue.redis_queue
uv run --extra redis python -m examples.run_input_queue.redis_queue --polling
```

The Redis example needs a disposable, writable Redis server that supports Lua. Set `QUEUE_REDIS_URL` to override the default `redis://127.0.0.1:6379`. The demo creates unique keys and removes them after use. SQLite uses a temporary file on one host. Keep that file off network filesystems.

Each example runs both `Runner.run` and `Runner.run_streamed`. SQLite and Redis also check conditional writes and use a separate sender process for each update.

The in-memory example shows how `add_input()` lets the first request finish while `steer()` interrupts the second one. The third request receives both updates. The same sequence follows under `Runner.run_streamed`.

```text
InMemoryRunInputQueue | same event loop | no polling

Runner.run
  Request 1    Announce the meeting.
  add_input()  Include Room 2.
  Draft        Meeting at 6 PM.
  Request 2    Revising the draft with the room number...
  steer()      Start at 7 PM.
  Request 2    Interrupted by steer().
  Request 3    Include Room 2. Start at 7 PM.
  Final        Meeting at 7 PM in Room 2.
```

## Choose a queue

The default `RunConfig.input_queue=None` performs no queue I/O. On one event loop, use `from agents import RunInputQueue` or `from agents.run_input_queue import InMemoryRunInputQueue` for the same class. Its `add_input`, `steer`, `pending_input` property and `take_pending_input` stay synchronous.

Both remote queues are included in the SDK. Use `SQLiteRunInputQueue(run_id, db_path=path)` for processes sharing a local file or `RedisRunInputQueue(run_id, redis_client=client)` across machines. Install the `redis` extra only for Redis.

The application creates a unique ID for each logical run. Authorize both workers for the same tenant and run before sharing the key. Generate each message ID before sending and save it with the operation and text if you may need to retry after a restart.

```python
from uuid import uuid4

from agents import RunConfig, Runner
from agents.run_input_queue.sqlite import SQLiteRunInputQueue

run_id = uuid4().hex
queue = SQLiteRunInputQueue(run_id, db_path="inbox.db", poll_interval=0.1)
sender = SQLiteRunInputQueue(run_id, db_path="inbox.db")

# In a producer, reuse this ID only when retrying this submission.
message_id = uuid4().hex
await sender.add_input("Include Room 2.", message_id=message_id)

# A separate correction gets its own ID.
correction_id = uuid4().hex
await sender.steer("Start at 7 PM.", message_id=correction_id)
```

For Redis, create a binary client on each worker. Keep it open until all operations and cleanup finish. Disable automatic retries to avoid masking the outcome of a committed write after a lost reply. Check that URL options and pool settings preserve this configuration. Allow hash commands (`HMGET`, `HGET`, `HSET`, `HDEL`) and `EVAL` on the primary. Allow `PUBLISH` and `SUBSCRIBE` for notifications. Reserve a pool connection per active subscription in addition to command connections.

```python
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from agents.run_input_queue.redis import RedisRunInputQueue

client = Redis.from_url(url, decode_responses=False, socket_timeout=5, retry=Retry(NoBackoff(), 0))
queue = RedisRunInputQueue(run_id, redis_client=client)
```

Submit updates while the receiver runs. Supply the same unique ID on retries. The SDK checks outstanding messages and the last 256 settled IDs. IDs accept 1 to 128 UTF-8 bytes. Both operations share a limit of 64 outstanding messages and 64 KiB of text. Limit each producer's rate. Protect the store, its backups and network traffic as conversation data. Only trusted code may write records. Disable eviction and expiration and never reuse a live key.

```python
config = RunConfig(input_queue=queue)

# For a regular run the SDK acquires and releases ownership automatically.
result = await Runner.run(agent, prompt, run_config=config)

# Alternatively, acquire before starting a stream and consume it in the same scope.
async with queue.consumer():
    stream = Runner.run_streamed(agent, prompt, run_config=config)
    async for event in stream.stream_events():
        await handle(event)
```

One worker owns a run at a time. Follow-ups are read at eligible turn boundaries. A steer requests a best-effort interruption of the current safe request. SQLite polls the header every 100 ms by default. Redis Pub/Sub wakes the runner on subscription and notification, with a five-second fallback check for missed signals. Choose `notification_mode="polling"` on a Redis receiver for 100 ms polling without subscriptions. Set `poll_interval` in seconds to tune either wait. A sender in either mode can wake subscribers. The signal carries no text. The runner always checks the stored header before interrupting. Tools, approvals, turn limits, deadlines and model restrictions still apply. A late message can remain unread. Publish the final answer only after the run and cleanup finish.

## Implement a custom backend

Subclass `RemoteRunInputQueue`, bind the instance to one authorized run and call `super().__init__(poll_interval=0.25)`. Implement two async methods. Use the SDK's SQLite and Redis implementations as references.

```python
async def read_fields(self, names: Sequence[str]) -> dict[str, bytes]: ...
async def commit(
    self, expected_head: bytes | None, changes: Mapping[str, bytes | None], *, notify: bool
) -> bool: ...
```

1. Read just the requested fields from one consistent snapshot. Omit missing fields. Raise on storage errors. Treat field values as opaque binary data.
2. Within one transaction or script, compare the current `head` bytes to `expected_head` (`None` requires absence). Return `False` only on a definite conflict with no changes. Apply the entire patch, including the new header. Delete fields mapped to `None` and preserve unspecified fields. Return `True` on success and raise on unknown outcomes.

The SDK maintains an ordered index of at most 64 outstanding messages, addresses text and receipts by message ID and checks ownership. Enqueue and settlement never have to rewrite unrelated text. Concurrent changes to one run can still conflict on its header.

Polling adapters can ignore `notify`. For push delivery, signal listeners after a successful commit with `notify=True` and override `watch_changes()` with an async generator. Yield on subscription, reconnect, notification and periodic timeout. Clean up subscriptions on cancellation or generator close. The SDK rechecks storage on every wakeup.

## Resume and recover

Save a paused RunState and the trusted run key together. Open the same queue on resume. Unread entries stay outside RunState. A Session can already own a message even if model dispatch fails. Save a returned state before switching workers. The queue cannot make Session, model or tool effects exactly once.

To move unread items into a paused state, exclude competing consumers, check the remaining turns and deadline, and snapshot `await queue.get_pending_input()`. Stage each text with `state.add_input` only if the state allows it. Save the state and exact ordered IDs durably before `await queue.confirm_transfer(ids)`. Reconcile uncertain replies against that saved receipt before resuming. A crash after `take_pending_input()` can lose the drained items.

A crashed owner has no automatic expiry. Stop the old worker first. Only an authorized operator should call `snapshot = await queue.inspect_recovery()`. Reconcile every item in `snapshot.applying` with independent evidence. Use `"retry"` only for proven untouched IDs and `"settle"` for transferred IDs. Leave unknown outcomes blocked. Call `await queue.recover(generation=snapshot.generation, revision=snapshot.revision, dispositions=decisions)` with a decision for every applying ID. A stale snapshot fails. Never delete the record to release ownership.

If cancellation or an unknown write result interrupts a destructive drain or a regular result handoff, inspect `queue.interrupted_transfer` on the **same instance** before discarding it. These local candidates also appear in `(await queue.inspect_recovery()).interrupted`. They may already have a copy in storage. Reconcile by ID against the store and any saved state before using another instance. The affected instance refuses another consumer or drain while it holds these candidates. This fallback cannot survive a process crash. Use the durable prefix transfer above when that matters.
