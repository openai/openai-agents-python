# Port a v0 workflow to the v1 preview

Keep your existing v0 worker and dependency lock while you port one workflow at a time. [Install v1](native/codex/README.md#install-the-preview) in a separate virtual environment. Both versions use the distribution name `openai-agents` and the import name `agents`.

In v1, Codex makes model requests and decides which tools to call. Python supplies the agent's instructions, tools, approvals and storage. If you use `Runner` on v0 or `agents.classic` from an earlier preview, keep that installation in its own environment until you can port the workflow.

## Port a text turn

Suppose your v0 application runs this function.

```python
from agents import Agent, Runner


async def answer(model: str, prompt: str) -> str:
    agent = Agent(name="Guide", model=model, instructions="Help plan a trip.")
    result = await Runner.run(agent, prompt)
    return result.final_output
```

In v1, call the agent directly. Supply a model ID and read the text from `output_text`. Set `OPENAI_API_KEY` and `OPENAI_MODEL` in the v1 environment. Save this as `guide.py` and run `python guide.py`. The request can incur charges.

```python
import asyncio
import os

from agents import Agent


async def answer(model: str, prompt: str) -> str:
    agent = Agent(name="Guide", model=model, instructions="Help plan a trip.")
    result = await agent.run(prompt)
    return result.output_text


print(asyncio.run(answer(os.environ["OPENAI_MODEL"], "Suggest a walk in Lisbon.")))
```

## Check what the workflow relies on

| v0 behavior | v1 migration |
| --- | --- |
| Python function tools | Register the business function with `agents.function_tool` and pass it in `Agent(tools=[...])`. Check its arguments, results and side effects. Bind application context in the function if it used a v0 run context. |
| Streaming | Use `async with agent.stream(prompt) as events`. Iterate over the events and call `await events.get_final_result()`. Update consumers for the v1 event types. |
| Shell and file tools | [Choose a workspace or sandbox](native/codex/README.md#choose-where-to-run-commands) and test approval and denial. Python function tools run on the worker even without workspace access. |
| Typed output | `output_text` is text. Validate the output in application code and handle invalid replies before using them. |
| Speech-to-speech with `RealtimeAgent` | Keep the Realtime connection, audio processing and handoffs in the v0 worker. You can port separate text workflows to v1 independently. |
| AnyLLM, LiteLLM and other Python model adapters | Keep adapter-based workflows on v0. The v1 agent takes a model ID and Codex sends the request. Passing a model ID alone does not reproduce an adapter's routing or credentials. |
| Guardrails, handoffs and tracing | Check when validation runs, which agent owns the next turn and which records you need. Keep the workflow on v0 until you can reproduce those behaviors. |
| Saved conversations | Start v1 sessions in a new store. Use [v1 checkpoints](native/codex/README.md#run-and-resume-a-conversation) to resume them. v0 session rows and `RunState` objects have a different format. |

For JavaScript projects, see the [Vercel AI SDK adapter](https://openai.github.io/openai-agents-js/extensions/ai-sdk/).

## Roll out one workflow at a time

1. Compare representative requests in both environments. Check results, tool effects, failures, approvals, latency and token usage. Use test tools for actions that would change real data.
2. Send new conversations for the ported workflow to v1. Continue existing v0 conversations on v0. Record the SDK version with each session ID so later turns reach the right worker pool.
3. Keep both stores until their conversations finish. To roll back, route new conversations to v0 and finish open v1 conversations on v1.

For the earlier API, use the [v0 SDK documentation](https://openai.github.io/openai-agents-python/).
