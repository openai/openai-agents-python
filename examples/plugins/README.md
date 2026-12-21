# Install and test Python plugins

Use `RunConfig(plugins=[...])` with the agent you already run. Packages do not activate themselves. Only install code you trust. Imports and callbacks have your process privileges and access to app context. Neither a plugin name nor a model request grants permission.

## Run the example

From this SDK checkout, use Bash, Python 3.10 or later and `uv`. No API key, running service or live customer data is needed. Building and installing may download Python dependencies.

```bash
bash examples/plugins/verify.sh
```

The script builds five wheels in `.tmp/plugin-wheels` and installs them in a temporary environment. It runs the [author's regression](turn/checks/__main__.py), [package tests](checks/__main__.py) and [app](app/__main__.py). The [protected-mode tests](redact/checks/__main__.py) also exercise split refusals and inspect every raw event. The app uses the Responses adapter with an in-memory HTTP transport. It prints the complete synthetic request bodies, never the headers. Do not print production bodies.

- The app configures the [first-party read cache](cache/README.md) **before** it imports another author's [lookup tool](lookup/src/orchard_lookup/__init__.py). It adds that unchanged object to the agent and the cache allowlist. Two calls for SKU `S1` produce one backend read per tenant. The next request contains two `item:red:S1` answers for red and two `item:blue:S1` answers for blue.
- On turn 2 only, [northstar-turn](turn/src/northstar_turn/__init__.py) appends `Include a receipt.` to `Find a product.`. The app records the plugin, version, turn, agent and field with `on_plugin_change`. This records the accepted patch before the app's model input filter. Check the provider body for the actual request.
- [harbor-redact](redact/src/harbor_redact/__init__.py) masks one exact literal across three provider deltas: `Code: viol`, `et-`, `42.`. Only forward `result.stream_text()` to the client. Do not also send raw events, errors, history or the final response.

| Recipient | Observed value |
| --- | --- |
| Client | `Code: ` then `█.` |
| App's `final_output` | `Code: violet-42.` |
| SQLite session | `Code: violet-42.` |
| Local trace processor | Two response spans with no text. The app sets `trace_include_sensitive_data=False` and replaces the network exporter. |

The text filter holds back a possible prefix until it can rule out a match. It releases any unmatched prefix on normal completion. An approval pause discards that prefix instead. For example, if the model sends `Code: viol` before a pause, the client gets only `Code: `. After approval, a new filter sees `et-42.` and passes it through. The checkpoint does not save filter state.

Treat each stream as a separate message. Joining independently filtered streams can recreate a private value across the boundary. If you need one message, filter the combined text again before delivery.

The filter does not recognize alternate encodings or spellings. Put it last so another filter can't restore private text. Streaming can deliver text before final output checks finish. If those checks must approve every byte, wait for approval before sending anything.

After the first chunk, closing the reader cancels delivery. Before the first pull, an async generator has not started and closing it does nothing. If a client leaves then, cancel the producer and drain the events without sending them:

```python
result.cancel()
async for _ in result.stream_events():
    pass
```

## Protect the app, session and traces too

Use `protect` **instead of** `redact` for the stronger boundary. The app runs a third tenant in this mode alongside the same cache and request writer. The provider still sends the three pieces. The client, `final_output` and SQLite each receive `Code: █.`. Model tracing is off for the underlying call. The local processor still receives SDK spans, but no response span or private text.

```python
from agents import RunConfig, Runner
from harbor_redact import protect


async def protected_reply(agent, question, session, send):
    config = RunConfig(
        plugins=[protect("violet-42", "teal")],
        trace_include_sensitive_data=False,
    )
    result = Runner.run_streamed(
        agent,
        question,
        session=session,
        run_config=config,
        error_handlers={"model_refusal": lambda info: info.error.refusal},
    )
    async for chunk in result.stream_text():
        await send(chunk)
    return result.final_output
```

The optional app handler turns a refusal into a normal answer. Without it, the SDK can raise a refusal error with the filtered text. The [installed test](redact/checks/__main__.py) sends a split refusal and a split text message. It checks the client, app, stored history, trace exports, raw events and the completed response. It also runs the ordinary, nonstreamed path.

**Why it waits.** The [model wrapper](redact/src/harbor_redact/protected.py) buffers until the provider finishes. It trusts the completed response, joins content parts and masks exact, non-overlapping literals. It emits a new filtered text or refusal delta and a new completed response, not the provider's snapshots, IDs, annotations or log probabilities. An incomplete or unsupported reply raises a generic error instead of falling back to the unfiltered stream. This costs first-token latency. The faster `redact` reader only changes client text.

**Scope.** Use client-managed history, a model that honors the SDK tracing setting, and one completed plain-text or refusal message per turn. Ordinary function calls can run in a separate turn. Do not use server continuations, hosted tools, handoffs, structured output, nested agents or provider-specific retries with this example. Keep the selected plugin installed on every run and resume. It does not scrub user input, existing history, tool arguments or results, other plugins, audio, application logs, network diagnostics or provider-side storage. Protect those channels separately. It is not a general detector of personal data. Use a new message at each turn boundary rather than joining independently scanned answers.

## Add a plugin to your app

These packages are local examples, not releases. This checkout reports version 0.28.0. The version range in the examples alone cannot distinguish it from a build without plugins. Install this checkout's wheel in a fresh environment, not a package of the same version from a registry. Before publishing, set the dependency floor to the first released SDK that supports plugin API 1.

To keep a local environment after running the verification script:

```bash
uv venv .tmp/plugin-app
py=.tmp/plugin-app/bin/python
uv export --frozen --no-dev --no-emit-project -o .tmp/plugin-deps.txt --quiet
uv pip install --python "$py" --require-hashes -r .tmp/plugin-deps.txt
uv pip install --python "$py" --no-index .tmp/plugin-wheels/*.whl
uv pip check --python "$py"
"$py" -I examples/plugins/app
```

For private packages, use an approved internal wheel directory instead of `.tmp/plugin-wheels`, or a single trusted package index. Pin the reviewed files and their hashes in your app's lockfile. Do not put registry credentials in plugin settings. Look for the keyword `openai-agents-plugin` in package metadata. List installed factories for your supported API without calling `load()`:

```bash
"$py" -I - <<'PY'
from importlib.metadata import entry_points
from agents.plugins import PLUGIN_API_VERSION

for ep in entry_points(group=f"openai.agents.plugins.v{PLUGIN_API_VERSION}"):
    print(ep.dist.name, ep.dist.version, ep.value)
PY
```

The entry point group is a discovery convention, not an SDK loader. Review the factory and its dependencies before importing. Pass the resulting plugin to each run, including resumes:

```python
from contextlib import aclosing

from harbor_redact import redact
from northstar_turn import turn_instruction

from agents import RunConfig, Runner


async def send_answer(agent, question, send):
    config = RunConfig(plugins=[turn_instruction("Be brief."), redact("violet-42")])
    result = Runner.run_streamed(agent, question, run_config=config)
    async with aclosing(result.stream_text()) as stream:
        async for text in stream:
            await send(text)
```

Use your existing agent and async text sender. Keep credentials, backend authorization, session choice and approvals in the app. If two plugins write the same field, the SDK rejects that turn before making a model request. The error names both packages, versions, field and turn. Give them different turns or remove one writer. Changing order does not resolve this conflict. To uninstall, drop the factory and its import, then remove that distribution from your app's dependencies. Do not remove required protections without replacing them.

## Package a fix as an independent author

A plugin can also supply `wrap_model`, a synchronous factory receiving a `ModelAttempt`. Its `model` is the host-selected model. Its `report_stream_usage` callback is present only when streaming. If you hold back provider events, call it with a safe snapshot when the provider reports usage. An interrupted stream may never publish its completion. Return a Model that forwards the request controls. The host retains settings, retry decisions and cleanup. If you consume a stream inside a wrapper, call `agents.plugins.check_cancelled()` after each pull. A provider can yield a final event while stopping. Close the iterator in the same task. For a synthetic completion, use `agents.plugins.read_response_usage(original)` to get the SDK counts, including per-request entries. Pass safe details to `agents.plugins.set_response_usage(fresh, usage, reported=original.usage is not None)`. This preserves accounting, not privacy. Copy only allowed fields as in the protected wrapper. When replacing an error, use `ModelBehaviorError(message, terminal_usage=usage)` with detached token totals to preserve accounting without forwarding the original payload. The SDK treats wrapped streams conservatively for replay. It rejects two model wrappers by name and version at installation. A wrapper is trusted code: it can see the original request and response.

Start with the [turn plugin's project file](turn/pyproject.toml) and [factory](turn/src/northstar_turn/__init__.py). Choose your own distribution name, module and entry point. Return an `agents.plugins.Plugin` with a stable name, the installed package version and the API version you tested. See [the public hook contracts](../../src/agents/plugins.py) for tool wrappers, per-run hooks, guardrails, request edits and text filters.

A sample report: “With northstar-turn 1.0.0, `turn=2` changes the first request.” The [old release](releases/turn-1.0.0) ignored the selected turn. The regression uses `ScriptedModel` to compare both actual requests. The fix checks `call.turn != turn`. Build the source archive and wheel, install just the rebuilt package in the environment above and rerun both checks:

```bash
uv build examples/plugins/turn -o .tmp/turn-release
uv pip install --python "$py" --no-index --upgrade .tmp/turn-release/northstar_turn-1.0.1-*.whl
"$py" -I examples/plugins/turn/checks
"$py" -I examples/plugins/checks
```

Expect `['Base', 'Base\nSecond']`. [verify.sh](verify.sh) tests the actual old-to-new install in fresh processes: it first verifies the reported wrong result, then upgrades only `northstar-turn`. Give users the tested wheel and archive through their chosen registry after review. For another report, include the SDK, plugin and API versions, registration order, affected turn and a synthetic reproducer. Omit real prompts, keys and tool arguments.
