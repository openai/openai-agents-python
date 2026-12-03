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

## Choose how to continue later

- **Reopen by SDK session ID.** Use `storage=` as in the SQLite example. Save `session.id` before the first turn. After a graceful interruption, the SDK can save a checkpoint of the interrupted turn.
- **Continue from a checkpoint.** Pass `state=result.state` to the next run. This leaves the original stored session unchanged. Add `storage=db` to save the copy under a new ID.

The development branch deprecates `store=` and `conversation_id=`. With these older arguments, an unknown key starts a new conversation, and the SDK saves only completed turns. For new sessions, save the SDK's `session.id` alongside your application's record ID. An existing conversation key may differ from the SDK session ID.

Recreate the agent with the tools, approval checks, and execution permissions you want to allow. In alpha.3, `state=` and `store=` skip the checks for missing callbacks or executors that apply when you resume with `session_id=`. The example uses `environment=None` to disable built-in shell and file access.

Keep `tutor.db`, its `tutor.db.locks/` directory, and checkpoints private. A checkpoint can contain instructions, tool data, and workspace paths. It doesn't include the files in that workspace.

See [what survives an interruption or crash](runtime.md#what-survives-the-turn). Confirm what each tool did before retrying.

See the API reference for [session methods](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/session/#openai_agents.codex.session.Session) and [options for opening a session](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/agent/#openai_agents.codex.agent.Agent.session).

Next, [stream an answer](streaming.md) to display text as it arrives.
