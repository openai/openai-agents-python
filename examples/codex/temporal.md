# Use Codex with existing Temporal activities

With Temporal 1.28.0, change one worker import to run Codex and Classic workflows on the same worker. Keep your plugin constructor, activity registrations and `activity_as_tool` calls. The adapter records each Codex model call as a Temporal activity. Your tools keep their existing activity names, timeouts and retry policies.

## Pin the alpha

Use a fresh environment. You need a commit that contains both `openai_agents.experimental.model_steps` and `openai_agents.experimental.temporal`. The published `1.0.0a3` release lacks these modules. A source build can have the same version number. Check the [build prerequisites](../../native/codex/README.md#build-from-source) first.

In your application, set `SDK_SHA` to the full 40-character commit ID from the adapter PR. After merge, you can use a tested commit from `v1-alpha` that contains both modules. Run these commands from the directory containing your application's `pyproject.toml`.

```sh
: "${SDK_SHA:?Set SDK_SHA to the full SDK commit ID}"
uv add --raw "openai-agents @ git+https://github.com/openai/openai-agents-python.git@$SDK_SHA" \
  'temporalio[openai-agents,opentelemetry]==1.28.0'
uv pip check
uv run --locked python -I -c 'from openai_agents.experimental.temporal import OpenAIAgentsPlugin'
```

`--raw` replaces an existing `openai-agents==0.22.2` pin with the Git URL. Remove any other constraints on v0. Temporal 1.28.0 imports OpenTelemetry even when tracing is off, so include its `opentelemetry` extra. Omit the SDK's `openai-agents[temporal]` extra, which pins Temporal 1.34.0.

Commit `pyproject.toml` and `uv.lock`. Use `uv sync --locked` to install the same build wherever you run a worker or replay its history.

## Change the worker import

Import the adapter **before** any workflow module or other import of Temporal's Agents integration. Use the same import in a client that configures the plugin and in your replayer.

```diff
-from temporalio.contrib.openai_agents import OpenAIAgentsPlugin
+from openai_agents.experimental.temporal import OpenAIAgentsPlugin
```

Temporal 1.28.0 imports the v0 `agents` namespace. Importing the adapter makes that name refer to v1 Classic for the life of the process. The adapter rejects a separate `agents` installation. A version pin alone cannot provide these imports or record Codex calls.

To select **Codex** in a workflow, import `Agent` from `openai_agents` and call `await agent.run(prompt)`. Existing imports from `agents` still select **Classic**. Keep importing `activity_as_tool` from `temporalio.contrib.openai_agents.workflow`. Build each Codex agent with the activity tools it may call. You can create multiple agents inside a workflow. The deprecated Codex `Runner.run(agent, prompt)` delegates to `agent.run` and gets the same per-call replay.

## Verify replay without an API key

Put the [Temporal CLI](https://github.com/temporalio/cli/releases/tag/v1.6.2) on your `PATH`. From your application directory, run [temporal_replay.py](temporal_replay.py) from an SDK checkout at the pinned commit.

```sh
OPENAI_AGENTS_DISABLE_TRACING=1 uv run --locked python -I \
  /path/to/openai-agents-python/examples/codex/temporal_replay.py
```

The example starts a local Temporal server and a scripted model. The model requests one lookup and then two in parallel. After both servers stop, the replayer checks the history offline. Expect `Replayed three model calls and three tool calls without repeating any.`

## Limits and upgrades

- Use fresh text turns and activity tools. The adapter uses the [experimental model-step hooks](../../src/openai_agents/experimental/model_steps.py). They exclude executors, policies and subagents. Streaming and sessions bypass them. Keep those operations outside workflows.
- The plugin registers `codex_model` unless you set `register_activities=False`. In that case an activity worker on the model task queue must register it. Codex defaults to one attempt. An explicit model retry policy applies to both runtimes. Codex requires remote model activities without heartbeats or dynamic summaries. `model_provider` configures Classic only.
- Replay reuses completed activities. Workflow code, including the callback that schedules a tool, runs again. Keep side effects in activities. If a worker crashes before Temporal records the result, a retry can repeat the effect. Use idempotency keys where needed.
- Protect activity inputs and results as conversation data. Start the trial on a new task queue. Keep the pinned build available for histories it created. Before switching to a future Temporal plugin with native v1 support, test replay of those histories or let the old workflows finish.
