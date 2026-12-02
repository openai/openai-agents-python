# Move a v0 workflow to v1

The v1 SDK keeps the `openai-agents` distribution name and moves SDK imports from `agents` to `openai_agents`. Use Classic to keep a workflow on the Python loop, or port the workflow to Codex. v1 provides no `agents` alias and does not migrate code or conversations automatically.

If you are choosing between running the loop in your application and using a hosted service, [compare the interfaces](README.md#choose-an-interface) first.

Keep your existing v0 dependency lock and [install v1](native/codex/README.md#install-v1) in a separate virtual environment while testing the change. Classic support during v1.x focuses on major bugs and security fixes.

## Update existing imports

To retain the earlier Python loop, move imports to `openai_agents.classic`. Realtime has its own namespace and uses Classic tools. Voice pipelines remain under Classic.

| Earlier import | v1 import |
| --- | --- |
| `from agents import Agent, Runner` | `from openai_agents.classic import Agent, Runner` |
| `from agents import function_tool` | `from openai_agents.classic import function_tool` |
| `from agents.voice import VoicePipeline` | `from openai_agents.classic.voice import VoicePipeline` |
| `from agents.realtime import RealtimeAgent, RealtimeRunner` | `from openai_agents.realtime import RealtimeAgent, RealtimeRunner` |
| `from agents.extensions.models.any_llm_model import AnyLLMModel` | `from openai_agents.classic.extensions.models.any_llm_model import AnyLLMModel` |
| `from agents.extensions.models.litellm_model import LitellmModel` | `from openai_agents.classic.extensions.models.litellm_model import LitellmModel` |
| `from agents.sandbox import SandboxAgent` | `from openai_agents.classic.sandbox import SandboxAgent` |
| `from agents.tracing import trace` | `from openai_agents.classic.tracing import trace` |
| `from agents import __version__` | `from openai_agents import __version__` |
| Other v0 SDK paths | Move `agents.realtime.*` to `openai_agents.realtime.*` and remaining v0 paths to `openai_agents.classic.*`. |

Install the [optional dependencies](native/codex/README.md#install-optional-dependencies) for the features you use, such as `voice`, `any-llm`, or `litellm`. Importing the SDK alone does not install those dependencies.

The repository's historical v0 documentation, examples, and tests still use earlier imports in places. Apply this mapping to copied examples. If you used `agents.classic` from an earlier v1 build, replace that prefix with `openai_agents.classic`.

Check each import before replacing a prefix. An application can also have its own module named `agents`. Split mixed imports, update dynamic imports and test patch targets, and check third-party libraries for dependencies on the old package path.

Classic and Voice share the Python tracing provider and OpenAI client defaults. Realtime uses Classic tools and Python tracing types and has its own server tracing settings. Codex uses its own tools, configuration and telemetry. Classic's experimental Codex extension stays under `openai_agents.classic.extensions.experimental.codex`.

For a v0 text workflow, keep the Python loop and its `final_output` result.

```python
from openai_agents.classic import Agent, Runner


async def answer(model: str, prompt: str) -> str:
    agent = Agent(name="Guide", model=model, instructions="Help plan a trip.")
    result = await Runner.run(agent, prompt)
    return result.final_output
```

### Split mixed imports

A single v0 import can bring in both the Python runner and the Realtime module.

```python
from agents import Agent, Runner, __version__, realtime
```

In v1, split that line into two imports. Import `Agent` and `Runner` from Classic to keep the Python loop. Importing them from the package root selects Codex.

```python
from openai_agents import __version__, realtime
from openai_agents.classic import Agent, Runner
```

### Migration prompt

After [installing v1](native/codex/README.md#install-v1), copy this prompt into your coding agent.

```text
Migrate this Python application from the OpenAI Agents SDK v0 to v1.
Preserve the Python loop, tools, model settings, tracing, and saved sessions.

- Identify imports from the v0 SDK. Leave application-owned modules and
  imports already starting with openai_agents alone. Flag ambiguous
  agents imports for review.
- Move agents.extensions.experimental.codex and its submodules to
  openai_agents.classic.extensions.experimental.codex.
- Move agents.realtime and its submodules to openai_agents.realtime.
- Import realtime and __version__ from openai_agents.
- Move all other v0 SDK imports, including Agent and Runner, to
  openai_agents.classic. Split mixed imports and preserve aliases.
- Update dynamic imports and test patch targets. Flag third-party
  dependencies that still import agents.
- Run the project's tests in the v1 environment. Summarize the changes,
  test results, and any remaining migration work.
```

## Port a text turn to Codex

Import `Agent` and `Runner` from `openai_agents` to use Codex. These are the same classes exported by `openai_agents.codex`. If you used an earlier Codex build with `agents` imports, move its helpers to `openai_agents.codex` and check the current [session API](native/codex/README.md#run-and-resume-a-conversation).

Codex makes model requests and decides which tools to call. Python supplies instructions, tools, approvals, and storage. Review routing and credentials when moving from a Classic model adapter.

Set `OPENAI_API_KEY` and `OPENAI_MODEL` in the v1 environment. Save this as `guide.py` and run `python guide.py`. The request can incur charges.

```python
import asyncio
import os

from openai_agents import Agent, Runner


async def answer(model: str, prompt: str) -> str | None:
    agent = Agent(name="Guide", model=model, instructions="Help plan a trip.")
    result = await Runner.run(agent, prompt)
    return result.output_text


print(asyncio.run(answer(os.environ["OPENAI_MODEL"], "Suggest a walk in Lisbon.")))
```

`await agent.run(prompt)` uses the same Codex API as `await Runner.run(agent, prompt)`. Read `output_text` for Codex and `final_output` for Classic. If Codex returns no final text, `output_text` is `None`.

## Check what the workflow relies on

| Existing behavior | Migration choice |
| --- | --- |
| Python function tools | Keep Classic tools with Classic and Realtime agents. For Codex, register a function with `openai_agents.codex.function_tool` and pass it in `Agent(tools=[...])`. Check arguments, results, and side effects. Bind application context in the function if it used a Classic run context. |
| Streaming | For Codex, use `async with agent.stream(prompt) as events`. Iterate over the events and call `await events.get_final_result()`. Update consumers for the Codex event types. |
| Shell and file tools | For Codex, [choose a workspace or sandbox](native/codex/README.md#choose-where-to-run-commands) and test approval and denial. Python function tools run on the worker even without workspace access. |
| Typed output | Keep Classic structured output where required. Validate Codex `output_text` in application code before using it. |
| Speech-to-speech with `RealtimeAgent` | Use `openai_agents.realtime` with Classic tools. Keep the Realtime connection, audio processing, and handoffs in that workflow. Port separate text workflows to Codex independently. |
| Voice pipelines | Use `openai_agents.classic.voice` and the `voice` extra. |
| AnyLLM, LiteLLM, and other Python model adapters | Use the adapters under `openai_agents.classic`. Codex takes a model ID and sends its own requests. |
| Modal sandboxes | Use `modal` for Classic or `codex-modal` for the Codex VM executor. The two extras require separate environments. |
| Guardrails, handoffs, and tracing | Retain Classic when the workflow needs its validation, routing, or trace records. Before porting to Codex, check when validation runs, which agent owns the next turn, and which records you need. |
| Saved conversations | Classic retains its supported session and `RunState` formats. Restore approvals with the original agent graph and application callbacks. Keep existing Classic databases. For Codex, start new conversations in a separate store and resume them with [Codex checkpoints](native/codex/README.md#run-and-resume-a-conversation). |

For JavaScript projects, see the [Vercel AI SDK adapter](https://openai.github.io/openai-agents-js/extensions/ai-sdk/).

## Roll out one workflow at a time

1. Compare representative requests in the old and updated environments. Check results, tool effects, failures, approvals, latency, and token usage. Use test tools for actions that would change real data.
2. Route new conversations to the updated workflow. Continue existing conversations on their original SDK version and loop until you have verified state compatibility. Record the SDK version and loop with each session ID.
3. For a Codex port, keep both stores until their conversations finish. To roll back, route new conversations to the original workflow and finish open Codex conversations on Codex.

Use the [v0 SDK documentation](https://openai.github.io/openai-agents-python/) for Classic concepts, applying the import mapping above.
