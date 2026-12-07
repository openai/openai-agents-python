<a id="compare-v0-and-v1"></a>

# Migrating from v0

v0 and v1 of the OpenAI Agents SDK use the same `openai-agents` distribution name. Keep your v0 dependency lock and [install v1 in a separate environment](quickstart.md) using a wheel from the [GitHub release](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.5). The import selects the runtime. The wheel uses `openai_agents` and has no `agents` alias.

<a id="keep-a-workflow-on-the-python-loop"></a>

## Keep an existing workflow on Classic

Classic keeps the v0 Python loop. To keep using `Agent`, `Runner`, and `function_tool`, update your import.

```python
from openai_agents.classic import Agent, Runner, function_tool
```

- For Realtime, change `agents.realtime` to `openai_agents.realtime`, drop the deprecated `RealtimeRunner`, and open the session with `async with agent.start() as session`.
- For `VoicePipeline`, change `agents.voice` to `openai_agents.classic.voice` and [install the `voice` extra](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#install-optional-dependencies).
- For Temporal, install `temporalio[openai-agents,opentelemetry]==1.28.0` alongside the SDK wheel. Omit the SDK's `temporal` extra, which pins Temporal 1.34.0. [Import the experimental adapter](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/temporal.md) before importing workflows or Temporal's Agents plugin. The adapter maps `agents` to Classic for the life of the process.

Keep workflows on Classic when they need Python model adapters, handoffs, guardrails, typed outputs, or Python tracing. Classic also retains the experimental `codex_tool` for delegating tasks to the Codex CLI. Use Classic Python tools with Classic and Realtime agents.

During v1.x, Classic support focuses on major bugs and security fixes. Classic is planned for removal in a future release.

Continue using the [v0 guides](https://openai.github.io/openai-agents-python/beta/v0.html) with the updated imports. The [repository migration guide](https://github.com/openai/openai-agents-python/blob/v1-alpha/MIGRATION.md#update-existing-imports) lists additional mappings and optional dependencies.

<a id="the-same-tutor-side-by-side"></a>

## Compare a tutor run

Set `OPENAI_API_KEY` and `OPENAI_MODEL` in each environment. Both examples make billable model requests.

The v0 tutor uses the Python runner and reads `final_output`.

```python
import asyncio
import os

from agents import Agent, Runner

tutor = Agent(name="Tutor", model=os.environ["OPENAI_MODEL"])
question = "When did the Western Roman Empire fall?"
result = asyncio.run(Runner.run(tutor, question))
print(result.final_output)
```

The v1 tutor uses Codex and reads `output_text`.

```python
import asyncio
import os

from openai_agents import Agent

tutor = Agent(model=os.environ["OPENAI_MODEL"])
question = "When did the Western Roman Empire fall?"
result = asyncio.run(tutor.run(question))
print(result.output_text)
```

Save each example as `tutor.py` in its own environment and run `python tutor.py`. Each answer should identify 476 CE. To keep the first example on Classic with v1 installed, change its import to `from openai_agents.classic import Agent, Runner`.

<a id="what-changes-when-you-choose-codex"></a>

## Port a workflow to Codex

Work through one workflow at a time.

1. **Set the model.** Pass a model ID to `Agent` and omit the deprecated `name` argument. In alpha.5, custom [instructions](runtime.md#set-agent-instructions) replace the Codex base prompt by default. Omit `instructions` or pass `None` to keep the base prompt. To append your instructions to it, set `instructions_mode="codex"`.
2. **Run a turn.** Use `await agent.run(prompt)` and drop the deprecated Codex `Runner` import. Classic still uses its own `Runner`.
3. **Check the output.** Read `result.output_text`, which returns text or `None`. For a typed value, [validate a JSON answer](results.md) or keep `output_type` on Classic.
4. **Register tools.** Import `function_tool` from `openai_agents.codex`. Follow the [tool and approval example](tools.md) to register functions and check calls.
5. **Update streaming.** Replace `Runner.run_streamed()` and `stream_events()` with `agent.stream()`. Handle [Codex events](streaming.md) and await `get_final_result()`.
6. **Start a new conversation.** v0 can pass a session to `Runner.run()` or reuse `to_input_list()`. In Codex, [open a session, pass a checkpoint, or resume by ID](sessions.md).

Changing imports doesn't convert tools or saved conversations. Keep v0 and Classic sessions in their existing stores. Start Codex conversations in a separate store.
