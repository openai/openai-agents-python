# Stream an answer

A stream delivers events while the agent runs, including text updates and other activity.

## Display text as it arrives

Complete the [Quickstart](quickstart.md), then save this as `stream.py`. Running it makes a billable model request.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import TextDelta


async def main():
    tutor = Agent(model=os.environ["OPENAI_MODEL"])
    async with tutor.stream("When did the Western Roman Empire fall?") as stream:
        async for event in stream:
            if isinstance(event, TextDelta):
                print(event.delta, end="", flush=True)
        result = await stream.get_final_result()

    print()
    usage = result.usage.turn
    if usage is not None:
        print(f"Total tokens used in this turn: {usage.total_tokens}")


asyncio.run(main())
```

Run `python stream.py`. The response appears as text updates arrive. The token count follows if the provider reports complete usage.

## Use the completed result

`TextDelta` events can include intermediate assistant text. Use `result.output_text` when you need the final answer, which can be `None` if the turn produces no final text. The context manager closes the stream if your consumer exits early.

See the [event reference](https://openai.github.io/openai-agents-python/v1/ref/codex/events/) and [stream reference](https://openai.github.io/openai-agents-python/v1/ref/codex/stream/).

Next, [choose where to run commands and edit files](runtime.md#where-code-runs).
