# Open and resume sessions

A session keeps conversation history available across turns.

## Keep a session open for follow-up questions

[Set up the SDK and credentials](quickstart.md), then save this as `followup.py`. Running it makes billable model requests.

```python
import asyncio
import os

from openai_agents import Agent


async def main():
    tutor = Agent(model=os.environ["OPENAI_MODEL"])
    async with tutor.session() as session:
        await session.run("When did the Western Roman Empire fall?")
        result = await session.run("What century was that?")
        print(result.output_text)


asyncio.run(main())
```

Run `python followup.py`. The second answer should identify the fifth century using the first turn's history.

A model call limit applies to one turn. To keep the alpha.5 limit, pass `max_turns=10` each time you call `session.run()` or `session.stream()`. To remove the limit, pass `max_turns=None`. See [model call limits by SDK version](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#limit-model-calls).

## Reopen a session with SQLite

SQLite lets you return to a conversation after the Python process exits. Save this script as `saved.py` in a private directory. It writes history to `tutor.db` in the directory where you run it.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import SQLiteSessionStorage


async def main():
    tutor = Agent(
        model=os.environ["OPENAI_MODEL"],
        instructions="Answer history questions clearly and concisely.",
    )
    db = SQLiteSessionStorage("tutor.db")
    session_id = input("Session ID (Enter for new): ").strip()
    async with tutor.session(
        storage=db, session_id=session_id or None, environment=None
    ) as session:
        print("Session ID:", session.id, flush=True)
        question = input("Ask the tutor: ")
        result = await session.run(question)
        print(result.output_text)


asyncio.run(main())
```

Each run makes a billable model request. Run the script twice from the same directory.

1. Run `python saved.py`. Press Enter to start a session. Copy the ID the script prints and ask **When did the Western Roman Empire fall?** Wait for the answer and for Python to exit.
2. Run `python saved.py` again. Paste the ID and ask **What century was that?** Expect the same ID and an answer identifying the fifth century.

An unknown ID raises `SessionNotFound`. Check the ID and the database path. In a shared application, check that the caller can access the session before opening it.

If you upgrade from alpha.3 to alpha.5, stop all workers that share a Codex SQLite database. Back up the database, then upgrade the workers together. The two versions handle SQLite lock files differently. Keep Classic session databases separate.

## Choose how to continue later

- **Reopen by SDK session ID.** Use `storage=` as in the SQLite example. Save `session.id` before the first turn. After a graceful interruption, the SDK can save a checkpoint of the interrupted turn.
- **Continue from a checkpoint.** Pass `state=result.state` to the next run. This leaves the original stored session unchanged. Add `storage=db` to save the copy under a new ID.

The `store=` and `conversation_id=` arguments are deprecated. With these older arguments, an unknown key starts a new conversation, and the SDK saves only completed turns. For new sessions, save the SDK's `session.id` alongside your application's record ID. An existing conversation key may differ from the SDK session ID.

Recreate the agent with the tools, approval checks, and execution permissions you want to allow. Resuming with `session_id=` checks saved requirements for callbacks and executors. The older `state=` and `store=` paths do not perform all of those checks. Snapshots that require tool transforms or policy timeouts use version 2 and require the saved tool policies on every resume path. Earlier SDK versions cannot read those snapshots. The example uses `environment=None` to disable built-in shell and file access.

If an earlier alpha saved a compact conversation state, open that state on the original SDK with its matching agent settings and tools. Export `session.snapshot().to_json()` from the open session. On the new SDK, load the JSON with `ConversationState.from_json()` from `openai_agents.codex` and pass the state to `agent.session(state=..., environment=None)` to test it with your chosen prompt settings. Keep the original state until you verify the upgrade.

Keep `tutor.db`, its `tutor.db.locks/` directory, and checkpoints private. A checkpoint can contain instructions, tool data, and workspace paths. It doesn't include the files in that workspace.

See [what survives an interruption or crash](runtime.md#what-survives-the-turn). Confirm what each tool did before retrying.

See the API reference for [session methods](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/session/#openai_agents.codex.session.Session) and [options for opening a session](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/agent/#openai_agents.codex.agent.Agent.session).

Next, [stream an answer](streaming.md) to display text as it arrives.
