# Compare v0 and v1

Both versions use the `openai-agents` distribution name. The **import selects the runtime**. A v0 release provides the Python agent loop, or harness, under `agents`. In v1, `openai_agents` runs the embedded Codex core. **Classic**, under `openai_agents.classic`, packages the v0 Python loop as a supported transition path. Classic is planned for removal in a future release. There is no `agents` alias in v1. [Install v1 in a separate environment](quickstart.md) to try the same request with both versions.

## The same tutor, side by side

In v1, import `Agent` from `openai_agents` and call `await tutor.run(q)`. Set `OPENAI_API_KEY` and `OPENAI_MODEL` in each environment as described in the [quickstart](quickstart.md#4-run-the-tutor).

<div class="grid" markdown>

```python title="v0 · Python" hl_lines="4 10 14 15"
import asyncio
import os

from agents import Agent, Runner


async def main():
    model = os.environ["OPENAI_MODEL"]
    tutor = Agent(
        name="Tutor",
        model=model,
    )
    q = "Why was Rome built on hills?"
    result = await Runner.run(tutor, q)
    print(result.final_output)


asyncio.run(main())
```

```python title="v1 · Codex" hl_lines="4 9 11 12"
import asyncio
import os

from openai_agents import Agent


async def main():
    model = os.environ["OPENAI_MODEL"]
    tutor = Agent(model=model)
    q = "Why was Rome built on hills?"
    result = await tutor.run(q)
    print(result.output_text)


asyncio.run(main())
```

</div>

Save either example as `tutor.py` and run `python tutor.py` in its environment. Each makes a billable request. To run the **v0** example with the v1 wheel, change its import to `from openai_agents.classic import Agent, Runner`.

## What changes when you choose Codex?

| Task | Python loop (v0) | Codex runtime (v1 default) |
| --- | --- | --- |
| Define an agent | `Agent(name=...)` requires a name and can use a default model. | [`Agent(model=...)`](ref/codex/agent.md) requires a model ID. Instructions extend the Codex base instructions. |
| Run a turn | `await Runner.run(agent, prompt)` | `await agent.run(prompt)` |
| Read the answer | `result.final_output` can be text or a typed value. | `result.output_text` is text or `None`. |
| Register a function | Use a Python-loop tool, such as `agents.function_tool`. | Use [`openai_agents.codex.function_tool`](ref/codex/tool.md). Register the function with the Codex agent. |
| Stream a turn | `Runner.run_streamed(agent, prompt)`, then iterate over `result.stream_events()`. | `async with agent.stream(prompt) as events`, then iterate over `events`. Use `await events.get_final_result()` for the result. The event types differ. |
| Continue a conversation | Pass a session to `Runner.run` or reuse `result.to_input_list()`. | Open a [Codex session](ref/codex/session.md) for multiple turns, pass `state=result.state` to the next run, or resume by ID with Codex storage. |

## Keep a workflow on the Python loop

Classic lets you move one workflow at a time. Support during v1.x focuses on major bugs and security fixes. For an existing v0 installation, the version menu takes you back to the v0 guides and their original imports. If you've installed v1, use the following paths for the Python APIs.

| v0 import | v1 import |
| --- | --- |
| `from agents import Agent, Runner` | `from openai_agents.classic import Agent, Runner` |
| `from agents import function_tool` | `from openai_agents.classic import function_tool` |
| `from agents.voice import VoicePipeline` | `from openai_agents.classic.voice import VoicePipeline` |
| `from agents.realtime import RealtimeAgent` | `from openai_agents.realtime import RealtimeAgent` |

Keep Classic tools with Classic and Realtime agents. If a workflow depends on Python model adapters, handoffs, guardrails, typed outputs, or tracing, you can keep it on Classic while you decide what to port. Classic also retains the experimental `codex_tool` that lets the Python runner delegate a task to the Codex CLI. With the v1 root import, Codex runs the whole conversation.

Changing imports doesn't convert tools or saved state. Keep existing sessions with their original loop and give new Codex conversations a separate store. See the [v1 migration guide](https://github.com/openai/openai-agents-python/blob/v1-alpha/MIGRATION.md#update-existing-imports) for optional dependencies and more import mappings, or [follow a Codex tool call](runtime.md).

## Migrate an earlier Codex preview

These deprecations apply to the v1 Codex runtime. The older names still work in this alpha. Import `Agent` from `openai_agents` and the replacement types and helpers from `openai_agents.codex`.

| Deprecated API | Migration |
| --- | --- |
| `Runner.run(agent, prompt)` | Call `await agent.run(prompt)`. Remove the `Runner` import from `openai_agents` or `openai_agents.codex`. |
| `Engine` | Use `await agent.run(prompt)` or `async with agent.stream(prompt) as events` for one turn. Use `async with agent.session() as session` for a live conversation. Read the runtime version with `codex_version()`. |
| `Agent(name=...)` | Omit `name`. Keep any display label in your application. |
| `text=prompt` on `run()` or `stream()` | Pass the prompt positionally or use `input=prompt`. |
| `workspace=path` | Pass `environment=LocalEnvironment(workspace_directory=path)`. |
| `sandbox=box` | Pass `environment=box`. |
| `TurnResult` | Use `RunResult`. |
| `Session.cancel()` | Call `await session.interrupt()`. |
| `openai_agents.codex.tool.tool` | Import `function_tool` from `openai_agents.codex`. |
| `PlanItem`, `PlanDelta` | In the SDK's default mode, plans written as assistant text arrive in `MessageItem.text` and stream as `TextDelta` events. |
| `WebSearchItem.results` | Hosted search sets this field to `None`. Inspect `query` and `action` for details about the search. |
| `ConversationStore` | Use `SessionStorage` for the storage protocol. |
| `store=` with `conversation_id=` | Use `storage=` for new sessions with generated IDs. To reuse an existing key, [resume with `session_id=` and an explicit environment](#migrate-stored-conversations). |
| `load_project_instructions()` in source previews | Codex discovers `AGENTS.md` in an existing workspace. For runs without an executor, pass trusted text to `Agent(instructions=...)`. See [project guidance](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/tool_access.md#load-explicit-project-guidance) for applications that load custom files. |

### Migrate stored conversations

**Resume an existing key.** If you previously used `store=storage, conversation_id="booking-42"`, pass the same backend and key to the current agent. Supply the execution environment explicitly when reopening the older record. For a session without shell or file tools, use `environment=None`.

```python
result = await agent.run(prompt, storage=storage, session_id="booking-42", environment=None)
```

If the backend has no record for `session_id`, the SDK raises `SessionNotFound`. Each worker that resumes a session saved through `storage=` must supply its required Python function tools, hooks and approval handler on the agent. See [what survives the turn](runtime.md#what-survives-the-turn) for executor settings.

**Create a generated ID.** Opening `agent.session(storage=storage)` saves an initial checkpoint under a new ID. Save `session.id` in your application **before the first turn** so you can recover after cancellation. If your application fails to save the ID, the initial checkpoint still exists in the backend. See the [two-turn Postgres example](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#store-sessions-in-postgres).

**Check what cancellation saves.** If a caller cancels an active turn, `store=` keeps the previous checkpoint. With `storage=`, the SDK saves the interrupted turn when cleanup and persistence succeed. The next turn can see results from tools that finished before the interruption. Check which actions a tool already performed before retrying with either API.

If your workflow depends on the SDK creating records under caller-chosen keys or rolling back snapshots on cancellation, continue using the deprecated `store=` and `conversation_id=` pair for that workflow during this alpha.
