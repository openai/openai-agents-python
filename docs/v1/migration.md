<a id="compare-v0-and-v1"></a>

# Migrating from v0

v0 and v1 use the same `openai-agents` distribution name. Keep your v0 dependency lock and [install alpha.3 in a separate environment](quickstart.md) to try v1. The import selects the runtime. v1 uses `openai_agents` and has no `agents` alias.

<a id="keep-a-workflow-on-the-python-loop"></a>

## Keep an existing workflow on Classic

Classic packages the v0 Python agent loop under `openai_agents.classic`. It provides a supported transition path while you migrate workflows individually. Support during v1.x focuses on major bugs and security fixes. Classic is planned for removal in a future release.

| v0 import | v1 import |
| --- | --- |
| `from agents import Agent, Runner` | `from openai_agents.classic import Agent, Runner` |
| `from agents import function_tool` | `from openai_agents.classic import function_tool` |
| `from agents.voice import VoicePipeline` | `from openai_agents.classic.voice import VoicePipeline` |
| `from agents.realtime import RealtimeAgent` | `from openai_agents.realtime import RealtimeAgent` |

Keep workflows on Classic when they need Python model adapters, handoffs, guardrails, typed outputs, or Python tracing. Classic also retains the experimental `codex_tool` for delegating a task to the Codex CLI. Keep Classic tools with Classic and Realtime agents.

Use the [v0 guides](https://openai.github.io/openai-agents-python/v0.html) for the Python loop, applying the v1 import mappings above. See the [repository migration guide](https://github.com/openai/openai-agents-python/blob/v1-alpha/MIGRATION.md#update-existing-imports) for more mappings and optional dependencies.

<a id="the-same-tutor-side-by-side"></a>

## Compare a tutor run

Set `OPENAI_API_KEY` and `OPENAI_MODEL` in each environment. Both examples make billable model requests.

The v0 tutor uses the Python runner and reads `final_output`.

```python
import asyncio
import os

from agents import Agent, Runner

tutor = Agent(name="Tutor", model=os.environ["OPENAI_MODEL"])
result = asyncio.run(Runner.run(tutor, "When did the Western Roman Empire fall?"))
print(result.final_output)
```

The v1 tutor uses Codex and reads `output_text`.

```python
import asyncio
import os

from openai_agents import Agent

tutor = Agent(model=os.environ["OPENAI_MODEL"])
result = asyncio.run(tutor.run("When did the Western Roman Empire fall?"))
print(result.output_text)
```

Save each example as `tutor.py` in its own environment and run `python tutor.py`. Each answer should identify 476 CE. To keep the first example on Classic with v1 installed, change its import to `from openai_agents.classic import Agent, Runner`.

<a id="what-changes-when-you-choose-codex"></a>

## Port a workflow to Codex

| Task | v0 Python loop | v1 Codex |
| --- | --- | --- |
| Define an agent | Requires a name and can use a default model. | Requires a model ID. The name is optional. Instructions extend the Codex base instructions. |
| Run a turn | `await Runner.run(agent, prompt)` | `await agent.run(prompt)` or `await Runner.run(agent, prompt)` with v1 imports. |
| Read output | `final_output` can be text or a typed value. | `output_text` is text or `None`. `final_output` returns the same value. |
| Register a tool | Use `agents.function_tool`. | Use `openai_agents.codex.function_tool`. See [Tools](tools.md). |
| Stream | Call `Runner.run_streamed()` and iterate over `stream_events()`. | Use `agent.stream()` and `get_final_result()`. Event types differ. See [Streaming](streaming.md). |
| Continue | Pass a session to `Runner.run()` or reuse `to_input_list()`. | Open a session, pass a checkpoint, or resume by ID. See [Sessions](sessions.md). |

Changing imports does not convert tools or saved conversations. Keep v0 and Classic sessions in their existing stores and start Codex conversations in a separate store.
