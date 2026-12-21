# Install and test independent plugins

Add a plugin to an existing agent by passing a `RunConfig` to the runner. The app chooses what to load and which tools to expose. Each directory below builds its own wheel, a Python package you can install with pip or uv.

| Distribution | Public factory | What it does |
| --- | --- | --- |
| [openai-agents-read-cache](cache/src/openai_agents_read_cache/__init__.py) | `read_cache` | The first-party example wraps reads the app selects. |
| [demo-lookup](lookup/src/demo_lookup/__init__.py) | `lookup_tool` | A separate author supplies an ordinary function tool. It has no cache dependency. |
| [demo-turn](turn/src/demo_turn/__init__.py) | `instruct_on` | Appends instructions to one model turn. |
| [demo-redact](redact/src/demo_redact/__init__.py) | `redact` | Masks a literal value even when the provider splits it across text chunks. |

## Run the installed app

Use Bash, uv and Python 3.10 or newer. Start in the SDK repository root with the Python plugin runtime change applied. This example requires `agents.plugins.PLUGIN_API_VERSION == 1`. The candidate SDK wheel still reports 0.28.0. A released SDK with the same version number may lack this API.

```bash
bash examples/plugins/verify.sh
```

The [script](verify.sh) builds the SDK and four packages. It copies the [app](app.py), [fixtures](fixtures.py) and [checks](checks.py) outside the checkout and installs wheels in a new virtual environment. It may download build and runtime dependencies. It needs no API key. The real Chat Completions adapter sends requests to an in-memory HTTP transport. The app installs a local trace processor in this test process. The trace assertions need local tracing enabled. If your environment sets `OPENAI_AGENTS_DISABLE_TRACING=1`, run the example in a dedicated environment where local tracing is permitted.

Read `.tmp/plugin-wheels/proof.json` for the exact request bodies, edits, client chunks and trace spans. The app checks the following results.

- Two calls with different IDs read `record/A/reader/42` once from the backend. Tenant B and a different permission in tenant A each trigger a new read. The app can deny a warm read, hide its output or pause for approval.
- The provider receives `Help.`, then `Help.\nCheck status.`, then `Help.` again. The change record identifies `demo.turn@1.0.1` and turn 2.
- The client sees `Ticket: [redacted]. Ready.`. The app's final output and SQLite history retain `Ticket: SYNTH-42. Ready.`. The app sets `trace_include_sensitive_data=False`, so all three generation spans have null input and output.

## Add plugins to your app

Install the wheels into your app environment. Use the local SDK wheel explicitly for this preview. For example, create a clean environment and list the installed plugin factories without loading them.

```bash
uv venv --no-project .tmp/plugin-app
uv pip install --python .tmp/plugin-app/bin/python .tmp/plugin-wheels/*.whl
uv pip check --python .tmp/plugin-app/bin/python
uv run --no-project --python .tmp/plugin-app/bin/python python -c '
from importlib.metadata import entry_points
from agents.plugins import PLUGIN_API_VERSION
print("Plugin API", PLUGIN_API_VERSION)
for ep in entry_points(group="agents.plugins"):
    print(ep.dist.name, ep.dist.version, ep.value)
'
```

Find prospective packages by the `openai-agents` keyword in your package index. The `agents.plugins` entry point group is a discovery convention in these examples. The SDK never loads entries automatically. Check the publisher, project source, Python and SDK requirements and plugin API before importing a factory. Plugins run as trusted Python code with access to your process and app context. Only install packages you trust. Keep credentials in the app's provider client.

In your existing async request handler, pass your configured agent and input to this function. Forward only the returned text chunks to the client.

```python
from contextlib import aclosing

from agents import RunConfig, Runner
from demo_redact import redact
from demo_turn import instruct_on


async def client_reply(agent, user_input, private_value):
    config = RunConfig(
        plugins=[instruct_on(1, "Keep replies short."), redact(private_value)],
        trace_include_sensitive_data=False,
    )
    result = Runner.run_streamed(agent, user_input, run_config=config)
    async with aclosing(result.stream_text()) as chunks:
        async for text in chunks:
            yield text
```

Keep raw events, exceptions, traces and stored messages private. The filter treats the client text as one stream and holds back at most `len(value) - 1` characters. It replaces exact, non-overlapping matches. It cannot detect alternate spellings or encodings. Streaming may expose text before an output guardrail finishes. If a guardrail must approve the entire answer first, wait for the complete result before sending any text.

For caching, follow `install()` in [app.py](app.py). Create the cache once and attach the lookup tool with `agent.clone(tools=[*agent.tools, lookup])`. Match the live tool object in `select`. Return `None` to bypass caching. The cache keys successful text reads by scope, agent name, tool identity, namespace, name and exact argument string. Different JSON formatting can cause a miss.

Use one cache instance per event loop. It stores up to 128 entries by default and evicts the oldest first. Include all access differences in the app-issued permission scope, including the user ID for personal data. Change the revision when policy or data changes. Only cache pure reads with an explicit test for success. The cache can retain raw output before the output guardrail applies.

Run authorization in input guardrails and approvals. Cache hits skip the handler, its argument validation and any inner wrappers. Place the cache last among tool wrappers so other wrappers also run on hits. Create a fresh cache or change the revision if a handler or inner wrapper changes. The SDK applies output guardrails to both fresh and cached values.

## Diagnose a conflict

Plugins run in registration order. The first tool wrapper is outermost. The SDK refuses two edits to one model field in one turn. In `proof.json`, the error names `demo.turn`, `app.tone`, `instructions` and turn 1. The provider receives no request for that turn. Remove one writer or assign it another turn. Reordering the list leaves the conflict in place. Use `on_plugin_change` to record accepted edits without logging their values.

## Package and fix your own plugin

Start from [turn/pyproject.toml](turn/pyproject.toml) and its [factory](turn/src/demo_turn/__init__.py). Choose a unique distribution, module, entry point and plugin name. Pin the plugin API you target and declare the SDK versions you test. Use the installed distribution version for diagnostics. Build a release locally. Install the new wheel with the candidate SDK in a fresh environment. Then run the package test.

```bash
uv build examples/plugins/turn --out-dir .tmp/turn-release
uv venv --no-project .tmp/turn-test
uv pip install --python .tmp/turn-test/bin/python .tmp/plugin-wheels/openai_agents-*.whl .tmp/turn-release/*.whl
uv run --no-project --python .tmp/turn-test/bin/python python -m unittest discover -s examples/plugins/turn
```

The [turn regression](turn/test_turn.py) uses `ScriptedModel` to inspect the first two calls. The sample bug report says that requesting turn 2 adds the instruction on turn 1. The verification script recreates this bug in a disposable 1.0.0 wheel. It checks the exact wrong result, upgrades only `demo-turn` to 1.0.1 and confirms only turn 2 changed. Finally it uninstalls `demo-turn` and reruns a cache test. The script keeps only the fixed wheels.

Report the package and SDK versions, plugin order and turn numbers. Include a small synthetic reproduction that shows the expected and actual changes. Exclude credentials, private records and raw production traces. After fixing the bug, bump the distribution version and test the built wheel. Use your normal release process to publish it. These examples upload nothing.

For private distribution, use a trusted private index configured for your environment, or share an approved wheel directly. For example, install the approved wheel without consulting any index. Use an environment with the candidate SDK installed.

```bash
uv pip install --python .tmp/plugin-app/bin/python --no-index .tmp/turn-release/demo_turn-1.0.1-py3-none-any.whl
```

To remove a plugin, remove its import and registration, restart the app and uninstall its distribution. Other plugins depend only on the SDK.
