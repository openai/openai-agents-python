# Use Codex with existing Temporal activities

With Temporal 1.28.0, change one worker import to run Codex and Classic workflows on the same worker. Keep your plugin constructor, activity registrations and `activity_as_tool` calls. The adapter records each Codex model call as a Temporal activity. Your tools keep their existing activity names, timeouts and retry policies.

## Pin the alpha

Use a fresh environment. Under **Install alpha.6** in the [release notes](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.6), copy your platform's wheel URL, including its `#sha256=` digest. Set `WHEEL_URL` to that URL. Run these commands from the directory containing your application's `pyproject.toml`.

```sh
uv add --raw "openai-agents @ ${WHEEL_URL:?Set WHEEL_URL to your release wheel URL}" \
  'temporalio[openai-agents,opentelemetry]==1.28.0'
uv pip check
uv run --locked python -I -c 'from openai_agents.experimental.temporal import OpenAIAgentsPlugin'
```

`--raw` records the wheel URL in your project. Remove any other constraints on v0. The experimental adapter requires `temporalio[openai-agents,opentelemetry]==1.28.0`. Temporal imports OpenTelemetry even when tracing is off. Omit the SDK's `openai-agents[temporal]` extra, which pins Temporal 1.34.0.

Commit `pyproject.toml` and `uv.lock`. The pinned wheel is platform-specific. Use `uv sync --locked` only on workers or replay systems with a platform compatible with that wheel.

## Change the worker import

Import the adapter **before** any workflow module or other import of Temporal's Agents integration. Use the same import in a client that configures the plugin and in your replayer.

```diff
-from temporalio.contrib.openai_agents import OpenAIAgentsPlugin
+from openai_agents.experimental.temporal import OpenAIAgentsPlugin
```

Temporal 1.28.0 imports the v0 `agents` namespace. Importing the adapter makes that name refer to v1 Classic for the life of the process. The adapter rejects a separate `agents` installation. A version pin alone cannot provide these imports or record Codex calls.

To select **Codex** in a workflow, import `Agent` from `openai_agents` and call `await agent.run(prompt)`. Use `openai_agents.classic` for Classic code. Temporal's existing imports from `agents` resolve to Classic after you import the adapter. Keep importing `activity_as_tool` from `temporalio.contrib.openai_agents.workflow`. Build each Codex agent with the activity tools it may call. You can create multiple agents inside a workflow.

## Upgrading from an earlier alpha

For new workflows, custom instructions replace the bundled prompt by default. To append your instructions to the bundled prompt, set `instructions_mode="codex"`. The bundled prompt uses a generic agent identity, so its wording can still change.

| Intended behavior | Codex agent arguments |
| --- | --- |
| Use the bundled prompt | Omit `instructions` or set `instructions=None` |
| Replace the bundled prompt (formerly `base_instructions`) | `instructions="Use metric units."` |
| Append to the bundled prompt | `instructions="Use metric units.", instructions_mode="codex"` |
| Clear the base prompt | `instructions=""` |

For existing workflows, keep workers on their original build and use a new task queue for the upgrade. Offline replay can reuse completed activities even when a newer build cannot reconstruct the original prompt to open a saved state.

To continue a saved conversation outside Temporal, first open its compact state on the **original** build with the matching agent settings and Codex tools. Save the full snapshot securely. This step makes no model call.

```python
async def export_snapshot(agent, saved_state):
    async with agent.session(state=saved_state, environment=None) as session:
        return session.snapshot().to_json()
```

On the **new** build, test the snapshot with your chosen prompt settings before switching. This continues a conversation. It does not move an in-flight Temporal workflow.

```python
from openai_agents.codex import ConversationState


async def continue_conversation(agent, snapshot_json, prompt):
    state = ConversationState.from_json(snapshot_json)
    return await agent.run(prompt, state=state, environment=None)
```

## Verify replay without an API key

Put the [Temporal CLI](https://github.com/temporalio/cli/releases/tag/v1.6.2) on your `PATH`. Get the [matching example checkout](README.md#get-the-examples). From your application directory, run [temporal_replay.py](temporal_replay.py) from that checkout.

```sh
OPENAI_AGENTS_DISABLE_TRACING=1 uv run --locked python -I \
  /path/to/openai-agents-python/examples/codex/temporal_replay.py
```

The example starts a local Temporal server and a scripted model. The model requests one lookup and then two in parallel. After both servers stop, the replayer checks the history offline. Expect `Replayed three model calls and three tool calls without repeating any.`

## Delegate on v1-alpha

These helpers require a wheel built from this checkout.

### Choose how to delegate

| When the manager needs to… | Use | What the manager gets |
| --- | --- | --- |
| Wait for a named specialist | Add `specialist.as_tool("research", "Check stock.", max_turns=4)` to its tools | The child's final text |
| Keep working while a generic child runs | Call `run_with_subagents(manager, prompt, child_tools=shared)` in the workflow | `start_agent(input)` returns an ID. `collect_agent(id)` waits for the text. |

Each child starts with a fresh conversation and cannot delegate again. A specialist uses its own configuration. Use the default text extractor and omit executors, approval policies and provider overrides. A generic child uses the manager's model, instructions and reasoning settings. Pass the same tool objects you gave the manager in `child_tools`. Pass `[]` to grant no tools. Leave out specialists and delegation controls.

By default, up to two generic children run at once and four can start per run. Set `max_active` and `max_children` to change those limits.

Generic children have no model call limit by default (`child_max_turns=None`). To bound costs, set a positive limit such as `child_max_turns=6`. Each child gets its own limit, independent of the manager's `max_turns`.

Each generic child inherits the manager's `max_function_tool_concurrency` setting. The limit applies to each agent separately. For example, a limit of one lets the manager and a child each run one tool at the same time.

A manager can call at most two named specialists in one response, even if they have different names. The adapter rejects a larger batch before any tool runs. Set `max_turns` on `as_tool` to limit each invocation.

The manager's `max_turns` and reported usage cover only its own calls. To track total usage, include the model activities for every child.

Collect a child to receive its result or error. Repeated collection reuses the same outcome. When the manager exits, the helper cancels unfinished children and waits for cleanup. A failed child that the manager never collects does not change the manager's result. Cancellation cannot undo an activity's effects.

## Limits and upgrades

- Use fresh text turns and activity tools. The [experimental model-step hooks](../../src/openai_agents/experimental/model_steps.py) exclude executors, policies, native `subagents=True`, deferred tools and persistent Code Mode sessions. Streaming and sessions bypass them. Keep those operations outside workflows.
- The plugin registers `codex_model` unless you set `register_activities=False`. In that case an activity worker on the model task queue must register it. Codex defaults to one attempt. An explicit model retry policy applies to both runtimes. Codex requires remote model activities without heartbeats or dynamic summaries. `model_provider` configures Classic only.
- Replay reuses completed activities. Workflow code, including the callback that schedules a tool, runs again. Keep side effects in activities. If a worker crashes before Temporal records the result, a retry can repeat the effect. Use idempotency keys where needed.
- Protect activity inputs and results as conversation data. Start the trial on a new task queue. Keep the pinned build available for histories it created. Before switching to a future Temporal plugin with native v1 support, test replay of those histories or let the old workflows finish.
