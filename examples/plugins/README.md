# Add a plugin to a Python agent

Install a package, call its factory, and pass the resulting `Plugin` to an existing agent. The app decides which code runs. Installing a wheel alone never turns on a plugin.

**Use trusted packages only.** Plugins run in the app's Python process, including when you use a sandbox. They can read app context, perform I/O and run arbitrary code. Review dependencies and pin the versions you trust. Keep credentials in app-owned clients. Treat model input, tool arguments and saved state as data. Bind the authenticated caller and permissions in the app on every invocation, including resume.

## Try the packages

Use Python 3.10 or later, `uv` and a POSIX shell. Start at the SDK repository root. **Use the private SDK wheel built in step 1.** The plugins require `openai-agents==0.28.1.dev1`. The published 0.28.0 lacks plugin API 1. The samples need no API key. Their model traffic stays in memory.

### 1. Build the SDK and four independent packages

The [preview builder](build_preview.py) copies the SDK into a temporary directory. It changes only the distribution version there, then runs `uv build`. The SDK's release metadata in the checkout stays at 0.28.0. Running `uv build` directly at the repository root produces a wheel that cannot satisfy the plugins' development pin.

```sh
set -eu
unset OPENAI_API_KEY
out="$(mktemp -d)"
uv run --no-project python examples/plugins/build_preview.py --out-dir "$out/wheels"
for package in lookup redactor tool_cache turn_note
do
    uv build "examples/plugins/$package" --out-dir "$out/wheels"
done
```

### 2. Install from a private directory

Run the next commands in the same shell. Install the SDK, its dependencies and the test tools first. Then point pip at the local directory only. You can use the same steps for wheels supplied by an internal build.

```sh
uv venv "$out/app"
py="$out/app/bin/python"
uv pip install --python "$py" "$out"/wheels/openai_agents-*.whl pip pytest pytest-asyncio
uv run --no-project --python "$py" python -I -m pip install --no-index --find-links "$out/wheels" \
    openai-agents-tool-cache==0.1.0.post1 agents-example-lookup==1.0.0.post1 \
    agents-example-turn-note==1.0.1.post1 agents-example-redactor==1.0.1
uv run --no-project --python "$py" python -I -m pip check
uv run --no-project --python "$py" python -I examples/plugins/discover.py
```

If your app locks `openai-agents==0.28.0`, the resolver will report a conflict. Test the preview in a copy of the app's environment. Point your app's SDK requirement at the private wheel and refresh the lockfile before adding plugins. Keep the prior lockfile so you can remove the plugins and restore the old SDK. Keep dependency checks enabled. If you have wheels from an earlier preview, use the exact plugin versions above so pip cannot select an older package with a wider SDK range.

[Discovery](discover.py) lists the distribution, version, import path and requirements of each installed package. Check that all four show `api_matches: true`. A matching API major means the package claims support for that contract. Verify the package owner and run its tests before you trust it. The script reads [entry point metadata](https://packaging.python.org/en/latest/guides/creating-and-discovering-plugins/) without loading a factory.

To find more packages, look for the `openai-agents-plugin` keyword in the package index or catalog you trust. Check each project's `Requires-Python` and `Requires-Dist` metadata and supported hooks. For a private index, use one trusted `--index-url` that serves all dependencies. Combining indexes with `--extra-index-url` can select a public package of the same name. See [pip's installation guidance](https://pip.pypa.io/en/stable/cli/pip_install/).

### 3. Run the checks

```sh
uv run --no-project --python "$py" python -I -m pytest -q examples/plugins/tests examples/plugins/*/tests
for example in combine provider delivery
do
    uv run --no-project --python "$py" python -I "examples/plugins/$example.py"
done
```

| Example | What to check in the JSON |
| --- | --- |
| [Combine four packages](combine.py) | The app installs the [first-party cache](tool_cache/README.md) before adding another author's [lookup tool](lookup/README.md). Two approved north reads make one backend call. South makes a second. A rejected call skips the cache. Removing only the cache makes the third call. A conflict names both writers before the provider runs. |
| [Trace a request change](provider.py) | The mock HTTP endpoint receives `Call price once.` on turn one only. An event identifies `example.turn-note` 1.0.1.post1 and `append_instructions`. Inspect both full JSON request bodies. The example omits headers. |
| [Follow a split value](delivery.py) | The provider sends `See TIC`, `KET-` and `42.`. The client, app and SQLite get `See [redacted].`. A second run returns `Cannot share [redacted].` as a refusal. Inspect the completed events, stored items and local trace exports. The model spans contain no input or response. |

## Extend an existing agent

The handler below accepts an agent, a question and an async function that sends one string to the client. The agent keeps its tools, instructions, hooks and other plugins. Cloning with `plugins=...` replaces the ordered list on the clone. The original agent stays available for rollback.

```python
from contextlib import aclosing

from agents import Runner
from example_redactor import redact
from example_turn_note import turn_note


async def reply(agent, question, send):
    note = turn_note(1, "Use metric units.")
    private = redact("TICKET-42")
    configured = agent.clone(plugins=[*agent.plugins, note, private])
    result = Runner.run_streamed(configured, question)
    async with aclosing(result.stream_text()) as chunks:
        async for chunk in chunks:
            await send(chunk)
```

For a cache, create one instance at app startup and reuse it across requests. Include the exact tool, tenant and every access dimension in the [read scope](tool_cache/README.md). A hit skips the tool body and inner wrappers. Enforce access with app approvals or tool input guardrails before that point. The cache retains raw results before output checks. Use it only for reads the app may store in memory.

Use `RunConfig(plugins=[...])` for behavior that follows handoffs. Run plugins execute before the active agent's plugins. Install tools on the agent allowed to use them. A run plugin cannot add tools to every agent. Set a new configuration before the next run. Keep installations fixed while a run is active.

## Write a plugin

Start with a factory that returns a named, versioned `Plugin`. This one uses the current run's context and rejects a handoff before its callback can run. It receives the declared destination name. For identity checks and dynamic destinations, enforce permissions in the app's handoff configuration.

```python
from dataclasses import dataclass

from agents import Plugin, PluginContext


@dataclass(frozen=True)
class Access:
    allowed_teams: frozenset[str]


def team_policy() -> Plugin[Access]:
    def check(ctx: PluginContext[Access], team: str) -> None:
        if team not in ctx.context.allowed_teams:
            raise PermissionError("Transfer blocked")

    return Plugin(name="example.teams", version="1.0.0", api_version=1, before_handoff=check)
```

Install `team_policy()` on the sending agent. Pass a trusted `Access` instance as `context=` to the runner. The SDK reports a blocked callback as `PluginError` with its package name, version and hook. Keep exceptions, causes and tracebacks on the server.

### Choose a callback

The first argument is a `PluginContext` except for `transform_text`, which receives the text stream alone. You can use synchronous or async functions for the observation and policy hooks. Wrappers are async. Stream transforms return async iterators.

| Hook | What a package can do |
| --- | --- |
| `on_agent_start(ctx, items)` | Inspect a copy of the starting input after the app's start hooks and before tool discovery. Raise to stop. |
| `before_model(ctx, request)` | Inspect a copy, return a `ModelPatch` for this turn, or return `None`. The app's `call_model_input_filter` gets the final edit. |
| `wrap_model(ctx, request, call_next)` | Await the non-streaming call with its retries. Return a `ModelResponse` to replace output or recover. The SDK keeps its provider's IDs and usage. Skipping the provider adds no usage. |
| `filter_assistant_text(ctx, kind, parts)` | Return a tuple with one string for each input part. The SDK calls this synchronous hook separately for `output_text` and `refusal` in each model response. Keep nonempty refusal parts nonempty. See [private delivery](#protect-assistant-text). |
| `filter_assistant_parts(ctx, parts)` | Read an ordered tuple of `AssistantTextPart` objects across all messages in one response. Each has a `kind` and `text`. Return one string per part, in order, from a synchronous function. Keep nonempty refusals nonempty. |
| `on_model_event(ctx, event)` | Inspect a copy of each model event or raise before delivery. On filtered turns this hook sees only the new events. The SDK handles failure frames directly. Tools wait for the stream to finish. |
| `require_approval(ctx, call)` | Use `call.matches(tool)` on the `PluginToolCall` to check the exact tool. Return `True` to request review of an automatic call. Returning `False` cannot waive app policy. The app decides with `RunState.approve` or `reject`. |
| `wrap_tool(ctx, call, call_next)` | Wrap or replace a local function with a `ToolOutcome` after approval and tool input checks. The app's output checks still run. Arguments are untrusted JSON. Use `call.matches(tool)` to check identity. |
| `before_handoff(ctx, team)` | Observe or veto a transfer. Earlier tools may already have run. |
| `before_output(ctx, output)` | Inspect a copy of a proposed final output or raise before the app's end hooks. Final guardrails can still reject it. |
| `transform_text(chunks)` | Transform client text from `stream_text()` in installation order. Put the [redactor](redactor/README.md) last so another transform cannot reintroduce private text. |

The experimental `OpenAIHostedMultiAgentModel` cannot resume a local tool approval on its original connection. If this model has an enabled function, the runner rejects any `require_approval` hook before connecting, even if that hook would return `False`. Choose a model that supports approval interruptions or disable those functions.

### Combine packages and diagnose a conflict

- For wrappers, the first plugin is outermost. Await `call_next()` once in the current task or return a replacement and skip the inner callbacks. The continuation expires when the wrapper returns. Keep retry policy in the runner. The SDK cannot undo external side effects.
- Catch only failures you can handle. A wrapper can recover from a timeout in its own work. A cancelled `call_next()` stops the chain. Use the SDK's model and tool timeouts for those calls. Let cancellation propagate during cleanup.
- An immediate stop prevents new work. Use `result.cancel(mode="after_turn")` to finish the current turn. Pass data through `ctx.state` if callbacks need to share it. The runner can execute them in separate tasks.
- With plugins active, the runner selects a streamed model failure after retries. An input rejection already known at that point takes priority. A later rejection during cleanup cannot replace the selected failure. Check `result.failure_stage` after consuming the stream.
- Only one plugin can replace `instructions` and one can replace `input` on a turn. Later hooks see earlier replacements. The runner adds all `append_instructions` lines after the replacements, in installation order. App filters may still change the request.
- Install a name once across the run and active agent. Give package tools distinct routed names or namespaces. A `PluginConflictError` names the competing owners. To resolve the conflict in [combine.py](combine.py), keep one writer or let both append instructions. Remove a package with `agent.clone(plugins=[p for p in agent.plugins if p.name != "example.turn-note"])`.
- Set `RunConfig(on_plugin_event=events.append)` with an empty list to record decisions such as patches, approval requests and wrapper replacements. The synchronous callback receives names, versions, turns and field names. It receives no model content or tool results. A patch event shows an edit. Only a provider capture proves what went over the wire.

### Choose what survives

`ctx.turn` starts at one. A turn-limit fallback reports the last admitted turn, or zero if the model never ran.

`ctx.state` is a dictionary for this installation in one runner invocation. Parallel calls can share it. Agent state follows the same agent when control returns. Run-wide state follows handoffs. Nested `Agent.as_tool()` calls inherit the run configuration unless you provide another one, and get fresh state. They do not inherit the parent's agent plugins.

A pause saves the runner's decisions. Resume with the current agent graph, required plugins, run configuration and authenticated context. Protect checkpoints against tampering. The SDK starts fresh plugin state and never loads code from a checkpoint. Keep durable data in an app-owned store. A closure such as the read cache lives as long as its plugin instance.

Give agents unique names when saving approvals. For otherwise identical agents, the SDK uses the ordered plugin names to tell them apart. It ignores package versions and rejects a remaining tie between agents with plugins. Keep the same bindings and order when you restore a checkpoint. Finish pending work before changing the graph.

### Protect assistant text

Use [`redact("TICKET-42")`](redactor/README.md) to protect assistant text and refusals. Install it in `RunConfig.plugins` to cover handoffs, or on one agent to cover its own model calls. The SDK applies assistant filters after trusted model wrappers and before app hooks, result items, guardrails, output validation and history.

Choose one filter per plugin. Use `filter_assistant_text` for separate policies on ordinary text and refusals. Use `filter_assistant_parts` when a value can cross from one kind into the other. For instance, a UI might display a text delta ending in `TIC` followed by a refusal starting with `KET-42`. The [redactor](redactor/src/example_redactor/__init__.py) checks the combined reply and both kinds individually.

Each plugin finishes its edits to both kinds before the next plugin sees the response. Keep later plugins from adding private text again.

On these turns the SDK requests model spans without payloads. The built-in Responses and Chat adapters skip the debug log that prints the reply, even when you enable data logging. The SDK waits for the model iterator to finish and close successfully. A failed close blocks delivery and tool execution. Each adapter still handles its own transport cleanup. After a clean finish the runner emits a delta for each filtered text or refusal part and one new completion. This delays the first token. The new completion preserves output items and usage. It omits request details such as tool definitions.

Original events, annotations, token probabilities and provider extensions to messages can carry the unedited text, so the SDK drops them. A refusal still raises `ModelRefusalError` unless the app handles it. [The example](delivery.py) shows both paths with a local trace processor.

This policy covers assistant text in one model response. Set separate rules for inputs, prior history, reasoning, tool calls and results, app fallbacks, provider retention, transport errors and debug logs. Trusted wrappers, filters and custom model code can read original content. Custom models must honor the SDK's tracing setting.

The SDK preserves provider IDs and request IDs from the transport. A JSON field named `_request_id` cannot supply a missing request header on protected turns. Keep private text out of IDs and other metadata.

### Choose a client stream

Choose one consumer per run. Use `stream_events()` to handle structured events. Send only `stream_text()` strings to a text client. That iterator handles ordinary text deltas across handoffs with the run and **starting agent's** client transforms. It skips refusals. If you need output guardrails to approve the reply before delivery, wait for the run to succeed. Set `run_in_parallel=False` on any input guardrail that must finish before work begins.

To show text incrementally while retaining the original in the app, use `redact("TICKET-42", client_only=True)`. This uses `transform_text` alone. It leaves `stream_events()`, final output, sessions and tracing unchanged. A provider that supplies only a completed message sends no deltas for this mode.

### Check host and history limits

`wrap_model` and both assistant filters require client-managed history. With server-managed conversations, the SDK also rejects `before_model` when handoff input checks require a complete history. These restrictions include `conversation` and `previous_response_id` in resolved `extra_args` and `extra_body`. Remove non-null selectors from both, even when one would override the other. Setting `store=True` alone does not select a conversation.

The local tool wrapper skips nested agent calls, MCP tools, hosted actions and session-bound sandbox capabilities. `SandboxAgent` uses runner plugins for ordinary calls. Realtime and audio hosts have separate event loops. Protect audio and transport events in the host.

### Write a model adapter for protected turns

A streaming model must yield a typed `ResponseCompletedEvent` with a `Response`. A dictionary cannot serve as the final event. The SDK treats an explicit failure as final, even when an adapter delivers the failure as a dictionary. A later success cannot authorize a tool call.

A model wrapper can edit its copy of a `ModelResponse`. Keep its output items typed. The runner checks the list after the wrappers return, including when a wrapper skips the provider or recovers from an error. A dictionary or an isolated text part in place of a message stops a protected turn before app hooks or tool execution.

#### Responses

An explicit failure, incomplete status or invalid status blocks delivery and tool execution even inside a completion event. This check covers assistant messages and local function calls.

A streaming provider can send completed items early and an empty output list at the end. The runner uses those items in output position order. Each position must be a nonnegative integer, including in WebSocket JSON. It accepts gaps and identical replays. It rejects conflicting positions, conflicting response IDs and a missing or malformed terminal list. A populated terminal list takes precedence over earlier items. An explicit failure on a progress event stops the turn.

The runner checks the tool calls before it releases the filtered events. A malformed namespace cannot redirect a call to a bare tool. A typed event must agree with its declared tag. For example, an item added to the stream cannot claim to be a completed tool call. A second completion or a new item after completion invalidates the turn. This also applies when the hosted multi-agent model keeps the connection open for an acknowledgment. The SDK checks the type and tag of each reasoning part and summary. Relabeling an assistant part as reasoning fails the turn. Genuine reasoning stays on its own channel.

#### Chat Completions

The SDK checks the selected choice before it buffers tool calls. A stream uses choice zero. A non-streamed response uses the first choice. The AnyLLM mapping adapter accepts decimal integer strings for choice and tool indexes. The SDK checks those indexes before conversion so a boolean or float cannot finish another choice's call or merge two tools. It accepts split arguments and repeated matching call IDs. A tool name or ID can arrive late. Each function call must include a string for its arguments, even for a no-argument tool (`"{}"` or `""`).

The SDK rejects competing call formats, fragments from different completion IDs, duplicate choices at the selected index in one chunk, a non-assistant role, conflicting tool identities and new output after the finish signal. The OpenAI endpoint requires a finish reason. Compatible providers can omit it. Continuation chunks can omit the role. A finish signal can arrive without a delta or with an empty object. A scalar or list cannot serve as the delta. A length limit or content filter can end a text reply, but cannot authorize a tool call.

#### Usage and errors

The SDK keeps nonnegative integer token counts, including cached and reasoning tokens. It checks each counter as the provider library supplies it. A missing or invalid count defaults to zero. A provider library can turn a numeric string into an integer before this check. The SDK keeps that number even if its digits also appear in private text. Treat numeric usage as a separate channel.

Each attempt keeps the latest usage report, including one sent during a progress event. If the provider omits the final report or disconnects, the SDK keeps the earlier one. A retry that succeeds counts all attempts.

For a custom model, an explicit report of zero tokens counts as a request. A synthetic reply with no report counts as zero requests. If the model returns a malformed item, the SDK records its reported usage once, even if a wrapper recovers with a local reply.

The built-in adapters can also count requests without token reports. A completed Responses request counts as one. On a Chat stream, the SDK counts the selected choice's finish even if conversion fails or another choice is invalid. An unfinished request with no report can leave zero recorded requests.

The hosted multi-agent model counts physical replies, including replies before a failed continuation. It does not charge for a local tool pause or an acknowledgment. If the run ends at a tool pause, its usage includes any earlier completed requests. The SDK leaves the already exported pause spans unchanged.

Per-request usage keeps the cache-write breakdown by lifetime when the provider library exposes those counters. The SDK drops custom usage fields and raw usage even if you set `preserve_raw_usage=True`.

If the adapter cannot validate a response or convert a Chat completion, retry callbacks and the app receive a `ModelBehaviorError` without the original payload. For a terminal Responses failure or incomplete response, the SDK keeps the event type and reported usage. It omits details that could quote the model, including error frames from a WebSocket response.

## Test and distribute a release

Use the [turn-note package](turn_note/README.md) as a template. Its [metadata](turn_note/pyproject.toml) advertises a factory under `openai_agents.plugins.v1`. Its [tests](turn_note/tests/test_turn_note.py) load that factory from the installed wheel and check three turns in both runner modes. Change the distribution name, import path, entry point, plugin name and version together. Declare the SDK range you tested. Before publishing, require a released SDK that provides plugin API 1.

To reproduce the sample bug report and verify an installed fix, use the wheels from step 1.

```sh
uv run --no-project python examples/plugins/turn_note/release_lab.py \
    "$out"/wheels/openai_agents-*.whl "$out"/wheels/agents_example_redactor-*.whl
```

The lab builds a faulty 1.0.0 package in a temporary directory. Its note repeats on turn three. The regression test fails, the lab installs 1.0.1.post1, and the same test passes. It checks that every other installed version stayed the same. In an app, pin the fixed wheel in your dependency file, update the lockfile and restart the process. To roll back, restore the previous pin and restart. The lab publishes nothing.
