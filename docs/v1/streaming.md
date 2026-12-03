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

The loop ignores other events. If you handle `RunRetrying`, keep reading the same stream. The runtime is already retrying. Wait for the result or [handle the error](runtime.md#when-a-turn-fails) before starting another turn.

## Use the completed result

[`TextDelta`](https://openai.github.io/openai-agents-python/v1/ref/codex/events/#openai_agents.codex.events.TextDelta) events can include intermediate assistant text. For the final answer, read [`result.output_text`](https://openai.github.io/openai-agents-python/v1/ref/codex/result/#openai_agents.codex.result.RunResult.output_text). Its value is `None` if the turn produces no final text.

[`get_final_result()`](https://openai.github.io/openai-agents-python/v1/ref/codex/stream/#openai_agents.codex.stream.TurnStream.get_final_result) consumes any remaining events. If you leave the `async with` block early, the context manager closes the stream.

Next, [choose where to run commands and edit files](runtime.md#where-code-runs).
