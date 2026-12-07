# Move a v0 workflow to v1

The OpenAI Agents SDK keeps the `openai-agents` distribution name in v1 and moves imports from `agents` to `openai_agents`. Keep the Python loop with Classic, or port a text workflow to Codex. The wheel has no `agents` alias. Changing imports doesn't migrate code or conversations automatically.

Keep your v0 dependency lock. [Install v1 in a separate virtual environment](docs/v1/quickstart.md) using a wheel from the [GitHub release](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.5). The package version is `1.0.0a5` and the embedded Codex version is `0.172.0`. Test one workflow at a time. Classic support during v1.x focuses on major bugs and security fixes. For a shorter overview, see [plan a v1 migration](docs/v1/migration.md).

## Update existing imports

For most v0 imports, replace the `agents` prefix with `openai_agents.classic`. Realtime and the package version have their own paths.

**v0**

```python
from agents import Agent, Runner, function_tool
```

**v1 Classic**

```python
from openai_agents.classic import Agent, Runner, function_tool
```

| For these v0 imports | Use this v1 module |
| --- | --- |
| `VoicePipeline` | `openai_agents.classic.voice` |
| `RealtimeAgent` | `openai_agents.realtime` |
| `SandboxAgent` | `openai_agents.classic.sandbox` |
| `trace` | `openai_agents.classic.tracing` |
| `__version__` | `openai_agents` |

Move all `agents.realtime.*` imports to `openai_agents.realtime.*`. Drop the deprecated `RealtimeRunner` and replace `async with await runner.run() as session` with `async with agent.start() as session`. Pass any `model`, `config`, `context`, and `model_config` arguments to `start()`.

For voice pipelines and model adapters, [install the extras you use](native/codex/README.md#install-optional-dependencies), such as `voice`, `any-llm`, or `litellm`. Each adapter needs its own extra.

```python
from openai_agents.classic.extensions.models.any_llm_model import AnyLLMModel
```

```python
from openai_agents.classic.extensions.models.litellm_model import LitellmModel
```

Check each import before replacing a prefix. Your application may have its own module named `agents`. Update dynamic imports and test patch targets. Check third-party libraries for dependencies on the old path. Apply the mapping to examples you copy from the v0 docs.

For Temporal, install `temporalio[openai-agents,opentelemetry]==1.28.0` alongside the SDK wheel. Do not install the SDK's `temporal` extra in that environment because it pins Temporal 1.34.0. [Import the experimental adapter](examples/codex/temporal.md) before importing workflows or Temporal's Agents plugin. The adapter maps `agents` to Classic for the life of the process.

Classic and Voice share the Python tracing provider and OpenAI client defaults. Realtime uses Classic tools and Python tracing types, with separate server tracing settings. Codex has its own tools, configuration, and telemetry. Classic's experimental Codex extension remains at `openai_agents.classic.extensions.experimental.codex`.

For example, a Classic text workflow still reads `result.final_output`.

```python
from openai_agents.classic import Agent, Runner


async def answer(model: str, prompt: str) -> str:
    agent = Agent(name="Guide", model=model, instructions="Help plan a trip.")
    result = await Runner.run(agent, prompt)
    return result.final_output
```

## Port a text turn to Codex

Import `Agent` from `openai_agents` and call `await agent.run(prompt)`. Drop the deprecated Codex `Runner` import and omit the deprecated `name` argument. Classic still uses its own `Runner`.

If the Classic workflow uses a model adapter, check routing and credentials before porting. Codex sends its own model requests.

Set `OPENAI_API_KEY` and `OPENAI_MODEL` in the v1 environment. Save the following as `guide.py`. Running `python guide.py` sends a billable model request.

```python
import asyncio
import os

from openai_agents import Agent


async def answer(model: str, prompt: str) -> str | None:
    agent = Agent(model=model, instructions="Help plan a trip.")
    result = await agent.run(prompt)
    return result.output_text


print(asyncio.run(answer(os.environ["OPENAI_MODEL"], "Suggest a walk in Lisbon.")))
```

The custom `instructions` replace the Codex base prompt. Omit `instructions` or pass `None` to keep the default. When upgrading from alpha.3, [set `instructions_mode="codex"`](docs/v1/runtime.md#set-agent-instructions) to keep appending your instructions to the default prompt.

`result.output_text` holds the last assistant message's text, or `None` if no text is available. [Check the message's phase](docs/v1/streaming.md#use-the-completed-result) if you need to exclude commentary.

## Check what the workflow relies on

### Tools and output

- **Python tools.** Keep Classic tools with Classic and Realtime agents. For Codex, register functions with `openai_agents.codex.function_tool` and pass them to `Agent(tools=[...])`. Bind application context in the function if it used Classic run context. Check arguments, results, and side effects. See [configure Codex tools](docs/v1/tools.md).
- **Shell and files.** [Choose a workspace or sandbox](native/codex/README.md#choose-where-to-run-commands) and test approval and denial. Python tools run on the worker even without workspace access.
- **Typed output.** Keep `output_type` on Classic. For Codex, [validate the completed answer in Python](docs/v1/results.md).
- **Guardrails and handoffs.** Retain Classic when the workflow needs its validation or routing. Before porting, check when validation runs and which agent owns the next turn.

### Streaming and saved state

- **Streaming.** Use `async with agent.stream(prompt) as events`, iterate over events, and call `await events.get_final_result()`. Update consumers for Codex event types. See [consume Codex streams](docs/v1/streaming.md).
- **Conversations.** Classic retains its supported session and `RunState` formats. Restore approvals with the original agent graph and application callbacks. Keep existing Classic databases. Start Codex conversations in a separate store and [resume Codex sessions](docs/v1/sessions.md).
- **Tracing.** Retain Classic when the workflow requires its trace records. Check which records the Codex workflow needs and [configure its runtime](docs/v1/runtime.md).

### Specialized integrations

- **Realtime.** Use `openai_agents.realtime` with Classic tools. Keep the Realtime connection, audio processing, and handoffs in that workflow. Port separate text workflows independently.
- **Voice.** Use `openai_agents.classic.voice` and the `voice` extra.
- **Model adapters.** Use AnyLLM, LiteLLM, and other Python adapters under `openai_agents.classic`. Codex takes a model ID and sends its own requests.
- **Modal.** Use `modal` for Classic or `codex-modal` for the Codex VM executor. Install them in separate environments.

For JavaScript projects, see the [Vercel AI SDK adapter](https://openai.github.io/openai-agents-js/extensions/ai-sdk/).

## Roll out one workflow at a time

1. Compare representative requests in the old and updated environments. Check results, tool effects, failures, approvals, latency, and token usage. Use test tools for actions that change real data.
2. Route new conversations to the updated workflow. Continue existing conversations on their original SDK version and loop until you verify state compatibility. Record the SDK version and loop with each session ID.
3. For a Codex port, keep both stores until their conversations finish. To roll back, route new conversations to the original workflow and finish open Codex conversations on Codex.

Use the [v0 SDK documentation](https://openai.github.io/openai-agents-python/beta/v0.html) for Classic concepts, with the import mappings above.
