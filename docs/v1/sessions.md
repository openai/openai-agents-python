# Continue a conversation

A session keeps conversation history available across turns.

## Keep a session open for follow-up questions

Complete the [Quickstart](quickstart.md), then save this as `followup.py`. Running it makes billable model requests.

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

## Choose how to continue later

- Keep a session open with `async with` when your application handles consecutive turns in one process.
- Save `result.state` as a checkpoint when your application needs to carry conversation history into another run. Pass it as `state=result.state` to the next run.
- Use session storage when you need to close a session and reopen it by ID, including after a worker restart. Save the session ID and use the same storage when reopening it. Follow the [SQLite resume example](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#run-and-resume-a-conversation).

History stays in memory by default. Keep stored conversations, checkpoints, and SQLite lock directories private. A checkpoint contains history but does not copy workspace files.

See the API reference for [session methods](https://openai.github.io/openai-agents-python/v1/ref/codex/session/#openai_agents.codex.session.Session) and [options for opening a session](https://openai.github.io/openai-agents-python/v1/ref/codex/agent/#openai_agents.codex.agent.Agent.session).

Next, [stream an answer](streaming.md) to display text as it arrives.
