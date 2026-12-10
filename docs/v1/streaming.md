# Display streaming text

A stream delivers events while the agent runs. The example below displays every [`TextDelta`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/events/#openai_agents.codex.events.TextDelta), including intermediate assistant text. To review text before showing it to users, skip the display loop and [check the completed result](#use-the-completed-result).

## Display text as it arrives

[Set up the SDK and credentials](quickstart.md), then save this as `stream.py`. Running it makes a billable model request.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import TextDelta


async def main():
    tutor = Agent(model=os.environ["OPENAI_MODEL"])
    question = "When did the Western Roman Empire fall?"
    async with tutor.stream(question) as stream:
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

If the connection drops, the model may repeat or change its answer on retry. The console prints text from both attempts. In an app that can update text on screen, [replace the preview](#replace-the-preview-in-an-app).

The loop ignores other events. If you handle `RunRetrying`, keep reading the same stream. The runtime is already retrying. Wait for the result or [handle the error](runtime.md#when-a-turn-fails) before starting another turn.

## Replace the preview in an app

Create a `StreamText` for each turn and pass every event to `update()`. Each string it returns is the entire preview so far. An empty string clears the preview. Only `None` means the display should stay as it is.

Add the function below before `main()`. Supply a synchronous `replace_text(text)` function that replaces the text of one message in your app. In `main()`, replace the `async with` block with `result = await display_turn(tutor.stream(question), replace_text)`.

```python
from openai_agents.codex.extensions.output import StreamText


async def display_turn(stream, replace_text):
    preview = StreamText()
    final_text = ""
    try:
        async with stream:
            async for event in stream:
                text = preview.update(event)
                if text is not None:
                    replace_text(text)
            result = await stream.get_final_result()
        if not result.stopped:
            final_text = result.output_text or ""
        return result
    finally:
        replace_text(final_text)
```

A WebSocket can reconnect without a `RunRetrying` event. The preview may still show a discarded draft. When the turn finishes, the function replaces the entire preview with the last assistant message. It clears the preview if the turn fails, is cancelled, stops early or returns no text.

Handle display errors inside `replace_text`. If `replace_text` raises an exception in the `finally` block, it can hide the original error or cancellation.

If users must see only approved text, skip the preview and [check the completed result](#use-the-completed-result).

## Use the completed result

[`result.output_text`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/result/#openai_agents.codex.result.RunResult.output_text) holds the last assistant message's text, or `None` if no text is available. A turn can end with a message labeled `commentary`.

[`get_final_result()`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/stream/#openai_agents.codex.stream.TurnStream.get_final_result) consumes any remaining events. If you leave the `async with` block early, the context manager closes the stream.

To check the answer first, omit the `async for` loop and keep the call to `get_final_result()`. Check the last assistant message's `phase` in `result.items`. See how to [reject commentary and validate a JSON answer](results.md).
