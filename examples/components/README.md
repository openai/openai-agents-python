# Agent components

A component adds a reusable behavior to an agent. Imagine a support team with two requirements. The agent should consult the team's returns procedure when it needs it. The team should also be able to observe function calls without changing what the agent can do.

```python
from pathlib import Path

from agents import Agent, Skill
from agents.components import Skills, ToolAudit

assets = Path("examples/components/assets")
policy = Skill.from_directory(assets / "plugins/returns/skills/policy")
support = Agent(
    name="Support",
    instructions="Help customers with their orders.",
    skills=[policy],
    experimental={"components": [ToolAudit(emit=print)]},
)
```

For direct skills alone, use `Agent(name="Support", skills=[policy])`. All component types are available from `agents.components`. For convenience, `agents` also exports `Skill` and `Plugin`. Both import paths give you the same classes.

Use `Skill` for one procedure and `Skills` to configure how the agent handles its catalog. The `experimental` field and its components, including `Skills` and `ToolAudit`, may change. If you need a type annotation for the whole `experimental` dictionary, use `from agents.agent import ExperimentalAgentConfig`.

Here the **skill** is the procedure, the **loader** makes that procedure available, and the **observer** receives notifications. The SDK supplies the loader because the agent has a skill. The application still decides which actions to expose, which orders the caller may access and when a refund needs approval.

### Where the examples keep their files

Start with [standalone.py](standalone.py) for a single skill or [plugin.py](plugin.py) for a plugin and a direct skill. The Python modules share an [ASSETS path](__init__.py) relative to this directory.

- [assets/skills/](assets/skills/) holds standalone skills and collections. For example, [postage](assets/skills/postage/) includes its own rate table and calculator.
- [assets/plugins/](assets/plugins/) holds complete plugins. Load [returns](assets/plugins/returns/) to get both procedures, or open its [policy](assets/plugins/returns/skills/policy/SKILL.md) directly as the example above does.
- [workflows/](workflows/) contains runnable applications that combine these packages.

The outer `assets/` directory is an example convention. Inside a skill, paths such as `assets/rates.json` are relative to that skill's `SKILL.md`. Copy the entire skill or plugin directory when reusing it.

## Choose a configuration point

| What you want to add | Where it belongs | What the SDK does |
| --- | --- | --- |
| An action such as looking up an order | `tools` | Exposes a callable with its existing checks and approval requirements. |
| A reusable Markdown procedure | `skills` | Advertises its name and description and supplies a reader. |
| A trusted package of skills and optional MCP declarations | `plugins` | Adds its procedures to the same catalog and uses only explicitly bound clients. |
| A catalog, its access defaults or an observer | `experimental["components"]` | Uses one `Skills` configuration and combines independent observers. |
| A workspace feature such as shell access | `SandboxAgent.capabilities` | Binds the selected capabilities to the sandbox session. |
| Another agent that should take over | `handoffs` | Switches to that agent and its own configuration. |

A tool can perform a refund. A skill can explain when to offer one. Reading a skill never grants permission to call the tool. Keep mandatory controls in application authorization, approvals and guardrails.

## Follow a skill through a turn

1. The application chooses a trusted directory. `Skill.from_directory` reads its regular `SKILL.md` file immediately. The document needs a name and description in its frontmatter. The app can also supply `Skill(name=..., description=..., markdown=...)` from memory.
2. The loader prepares the catalog and its tools together. With the default settings the first model request includes names and descriptions. The body stays out of that request.
3. The model may request `read_skill` with an exact catalog name. The reader returns the complete Markdown snapshot, including frontmatter. It accepts no host paths. A later file edit takes effect when the application creates a fresh snapshot.
4. With the default `run_llm_again` behavior, the next model request includes the tool result. The model can then apply the procedure or ask a follow-up question.

With the default full catalog, the SDK asks the model to read a requested or matching skill and follow its procedure within the agent's existing instructions and permissions. For example, "Where is my refund?" points to a refund lookup. "Rewrite the words refund pending" is an editing request. If the customer just asks for a status and both shipping and returns are possible, the model should ask which one they mean. These are instructions to the model. The SDK does not force a read or enforce the order of operations.

**Choose the stopping policy carefully.** These readers are ordinary function tools. Configuring `stop_on_first_tool` with a direct or packaged reader emits a `UserWarning` at construction. The stopping policy still applies. With `tool_use_behavior="stop_on_first_tool"`, a first call to `read_skill` can make the entire document the run's `final_output`. A first call to `list_skills` can return the full catalog. Apply the same care with named stop conditions and custom tool-output handlers. Keep the default if the model should interpret the result before the application displays an answer.

Only supply documents that the model and the intended audience may see. Tool results can enter conversation history, sessions and traces according to the application's settings. Switching agents changes which readers can be called. It does not erase content already in the conversation. This direct reader does not execute scripts, follow references or install a plugin.

## Replace one behavior and keep the rest

```python
from agents.components import ToolEvent

events: list[ToolEvent] = []
compact = support.clone(
    experimental={"components": [Skills(catalog="compact"), ToolAudit(emit=events.append)]},
)
```

An explicit loader replaces the implicit loader for every direct skill on this agent. Compact discovery initially lists names. It asks the model to match the requested task, check descriptions with `list_skills` when a name is unclear, and ask the user when the task itself is ambiguous. A passing mention alone is not a reason to open a procedure. Compact mode reduces the initial listing. It provides no hard token limit or guarantee of lower total cost. A browse call can leave both the short list and the full descriptions in the next request. Both modes use the same `read_skill` tool. An empty skill list produces no catalog or reader. Two explicit loaders are a configuration error even if they use identical settings.

The SDK snapshots the settings dictionary and the skill and component sequences at construction. Use `clone` to change the configuration. Omitting `experimental` retains all settings. Supplying a dictionary replaces the entire group, so include each observer you want to keep. Use `compact.clone(experimental=None)` to remove explicit settings and return to the default Full loader. Direct skills stay in place. Unknown keys and conflicting loaders fail during construction.

### When the application knows which procedure to use

For one run, give the Runner a clone with the trusted choice. The experimental loader resolves every ID before the first request. It includes each selected procedure once in this agent's instructions on each turn and leaves other discoverable skills available on demand. Passing the selection through a clone keeps it out of handoff targets and nested agents. Keep that clone for any resume. Reusing it for another run repeats the selection.

```python
from dataclasses import replace

from agents import Runner

restricted = support.clone(skills=[replace(policy, manual_only=True)])
chosen = restricted.clone(
    experimental={
        "components": [
            Skills(selected_skills=["standalone:policy"]),
            ToolAudit(emit=print),
        ]
    },
)
result = await Runner.run(chosen, "Can I return my jacket?")
```

A manual-only skill stays out of automatic discovery and ordinary reader dispatch. Quoting a name cannot select it. Only take selections from authorized application state. Short names must be unique across the whole catalog. The qualified form works even for a unique name. Unknown or ambiguous choices raise an error. Selecting a deferred document triggers its authorized read before inference. A selected procedure consumes input tokens on every request. Keep it short and protect instructions like other sensitive input.

### When two skills have the same name

```python
returns = Skill.from_directory(assets / "plugins/returns/skills/status", source="returns")
shipping = Skill.from_directory(assets / "skills/status", source="shipping")
desk = support.clone(skills=[policy, returns, shipping])
```

With only one status procedure its name is `status`. With both, the choices are `returns:status` and `shipping:status`. An ambiguous request returns the choices without delivering either document. The unrelated `policy` name stays short. Choose distinct source labels for duplicate names. The label identifies an application-selected source and never selects a filesystem location.

## Load a plugin into a text or voice agent

A plugin groups procedures and connection declarations. It supplies data to an agent. The application chooses which local packages to trust and which clients they can use. A plugin cannot register Python components.

Run [plugin.py](plugin.py) with `uv run python -m examples.components.plugin`. It starts with the returns plugin, then adds a direct shipping skill. Both sources provide `status`. The model can read either or both procedures in one run. The output shows which documents the reader actually returned.

```python
from pathlib import Path

from agents import Agent, Plugin, Skill
from agents.realtime import RealtimeAgent, RealtimeRunner

assets = Path("examples/components/assets")
package = Plugin.from_directory(assets / "plugins/returns")
if package.skipped:
    raise ValueError(package.skipped)
delivery = Skill.from_directory(assets / "skills/status", source="shipping")

chat = Agent(name="Orders", skills=[delivery], plugins=[package])
voice = RealtimeAgent(name="Orders", skills=[delivery], plugins=[package])
runner = RealtimeRunner(voice)
```

The [returns manifest](assets/plugins/returns/plugin.json) uses the [Agent Plugins 1.1.0 format](https://agent-plugins.org/specification). Choose a trusted directory that stays unchanged during inspection. The SDK validates the root manifest locally and reads each immediate `skills/<name>/SKILL.md` using the same frontmatter subset as standalone skills. An invalid manifest raises `UserError`. Invalid individual skills and unsupported entries appear in `package.skipped`. Symlink entries, executable hooks and extension behavior are unsupported. Check required entries before starting a run.

A plugin is a declaration. The SDK combines its accepted skills with direct skills before building one catalog. A plugin that supplies only an MCP client adds no skill reader. To use only the skills from a directory, omit `servers=` and review the unbound entries in `package.skipped`. To require specific skills, check their names in `package.skills` as [the plugin example](plugin.py) does. A missing entry can leave `package.skipped` empty. Keep the package in `plugins=` so the SDK retains its revision and the scope of its local script grant.

The two agents share the snapshot. They see `policy`, `returns:status` and `shipping:status`. Use `alias=` on `from_directory` to distinguish packages with the same name. To refresh a package, read it again and use `clone(plugins=[replacement])`. Clear packaged skills with `clone(plugins=[])`. Standalone skills remain available. On `Agent` and `SandboxAgent`, one experimental loader applies to both sources. A sandbox receives these procedures as tool results. Files are only staged through sandbox capabilities.

For an optional `mcp.json`, pass `servers={"orders": orders_client}` to `from_directory`. Use an application-owned `MCPServerStreamableHttp` with a trusted URL. The package declaration must contain only `type` set to `streamable-http` and a literal HTTPS `url` that matches the client's URL exactly. Keep credentials, approvals, connection setup and cleanup in the application. Connect before use and keep the client configuration stable. A package cannot start a server or select a new endpoint.

### Realtime sessions

Realtime uses the Full catalog. Observe calls through session events. A read adds a tool round trip before the model can use the document. The session sends the catalog and its reader together at startup, after handoffs and on `await session.update_agent(next_agent)`. Initial instruction and tool overrides, including SIP overrides, replace the application defaults and retain the skill catalog and its reader. To remove the reader, clear both sources on the agent.

A call from an earlier active response cannot switch to a replacement agent's tools. After a turn ends, calls carrying that response ID are refused. This also protects a replacement with only ordinary tools. The WebSocket adapter forwards the response ID and checks that tool settings were acknowledged before a new response began, including when attaching to an existing call. When attaching with `call_id` in the connection settings or URL query, the SDK refuses even ordinary tool calls from a response whose start it missed. Wait for settings confirmation and start a new response on that connection. An outstanding tool configuration can cause a refusal. The SDK assigns each settings update an ID and preserves an explicit `event_id` on raw updates. Use a unique ID for each pending update. A rejected tracing update leaves the active tools available. If a tool configuration is rejected, submit a new configuration with `update_agent()` and wait for confirmation before starting a fresh response. If an error has no client event ID while settings are pending, reconnect to restore a reliable association between writes and acknowledgements. Start a fresh response with the current settings. Custom transports should send matching turn and call response IDs. Without an ID or an active turn the SDK has only the current dispatch context. Custom transports must discard delayed calls they cannot associate with a turn.

A superseded lookup cannot initiate a new answer through the SDK's WebSocket transport. Custom transports own any response they defer after accepting an output. Earlier tool results may remain in shared conversation history. Start a separate session if the next agent must have no access to that history.

## Observe calls without taking control

`ToolAudit` observes `FunctionTool` invocations that the Runner dispatches for this agent. These include the direct skill readers, the sandbox's `exec_command` and MCP tools that the SDK wraps as functions when your application connects to a server. The server can be remote.

The sandbox's `apply_patch` uses `CustomTool` and produces no `ToolAudit` events. Use run or agent hooks to observe that path. Server-side actions in hosted MCP also fall outside this observer's scope.

Each `ToolAudit` receives a `ToolEvent` with a phase, agent name, tool name and call ID. The callback receives no arguments or results from the observed tool. Use a fast synchronous callback. Multiple observers run in registration order alongside the existing hook system. An ordinary exception from one observer does not stop the next or repeat a tool action.

A start event indicates invocation. An end event can include a call whose error was converted to a tool result. Cancellation or a propagated error may leave a start without an end. An approval denial prevents invocation. Use the payment service's own records to establish whether money moved. A parent observer does not automatically subscribe to the internal calls of a nested agent.

### Trace skill delivery

Open a `turn` in the Runner trace to see which procedures the SDK included in that model request. For example, in the [return quote workflow](workflows/return_quote.py), the app selects the store policy and the model can request the postage procedure. If the model looks up postage before asking for the weight, the next turn of that first run shows both routes.

```json
{
  "turn": 2,
  "skills": {
    "instructions": ["returns:policy"],
    "read_skill": ["standalone:postage"]
  }
}
```

When the customer supplies the weight, the example starts a new run. Conversation history retains the earlier text, but the previous read cannot enable a script in this run. The app selects both skills, so `instructions` now contains both names. Look for the `run_skill_script` tool result to verify the actual price.

- `instructions` lists application-selected procedures on each turn where their complete text remains in the instructions after filtering.
- `read_skill` lists newly delivered tool results. The SDK matches the call ID and the complete result as a string or a single `input_text` block after filtering. It reports each read once, even when later requests repeat the history.

A `read_skill` tool span can appear without a corresponding entry on the next turn if the run stops or a filter removes the result. A turn with neither route omits `skills`. The record describes what the SDK passed to the model adapter. It cannot confirm provider receipt or whether the answer followed the procedure. Replaying history from an earlier run or checkpoint does not count as a new read.

The `skills` field contains no documents or tool arguments. `RunConfig(trace_include_sensitive_data=False)` replaces each name with `null` to preserve the route and count. Disabling turn spans also removes this field. Other spans, tool results and saved history may contain sensitive data.

To diagnose configuration or loading issues, enable `Skills(diagnostics=True)`. This adds `component_resolution` on activation of an agent with this loader and a nonempty skill catalog. It also adds `skill_read` events for selection, requests, unknown or ambiguous names, access denial, fetching, sharing an in-flight load, cache hits and result length. Disabling tracing suppresses these spans.

For every run you might save and restore, give agents stable, unique names. Route a saved run to the same agent graph and skill revision that created it. For agents that share a name, `RunState` checks the skill snapshot and the declared paths from the starting agent. Use distinct route names even for conditionally disabled siblings on those paths. Declare each target directly or with `handoff(target)`. When a custom handoff returns an agent outside the declared graph, the SDK refuses to save if name-based restoration could lose or substitute the active agent's components. The same requirement applies to an active parent whose tool invokes an agent with components. Give these parents distinct names so the SDK can verify the binding before saving. The checkpoint checks the entire catalog, including local documents, selected entries, resources and known suppliers. Editing even an unrelated document can invalidate a pending approval. Restore the original configuration or start a new decision. Preserve the original local file paths. Restore pre-change prototype checkpoints on their original worker version. `RunState` rejects ties that leave skill or observer ownership ambiguous. Finish saved runs on the original configuration. A completed read remains part of history unless filtered. A pending direct reader request cannot be resumed against a new catalog. The application supplies the callbacks again when rebuilding the agents.

An approval covers the proposed call. Keep the approved effect in a trusted application record. Before writing, compare the current grant, amount, currency, destination and operation ID against that record. Request a fresh decision if the effect changed. Enforce idempotency at the service that performs the write, including retries of a saved run. See [the local refund example](workflows/returns_audit.py).

## Combine components with a sandbox

```python
from agents.sandbox import SandboxAgent
from agents.sandbox.capabilities import Shell

desk = SandboxAgent(
    name="Desk",
    skills=[policy],
    experimental={"components": [ToolAudit(emit=print)]},
)
shell_only = desk.clone(capabilities=[Shell()])
minimal = desk.clone(capabilities=[])
```

The sandbox selects filesystem, shell and compaction by default. An explicit capability list selects the whole set, including when it is empty. Adding an observer leaves that selection intact. All three agents above can read the supplied Markdown. The minimal agent gains no shell or filesystem tools from the reader.

Use the sandbox `Skills` capability when the procedure needs files in the workspace. Eager skills are staged through the manifest. The lazy `load_skill` tool returns a staging status and path. The agent still needs an authorized workspace reader to see the file. Keep workspace and direct skill names distinct when combining the two delivery methods.

## Keep file access and execution separate

The experimental `Skills` component controls discovery and access for both direct skills and plugins. You can omit it. The defaults are `catalog="full"`, `allow_resources=True` and `allow_scripts=False`. The sandbox capability `agents.sandbox.capabilities.Skills` stages files in a workspace and is a separate API.

| Setting | When enabled | When disabled |
| --- | --- | --- |
| `allow_resources` | The model can request supported text files from the snapshot. | The reader hides these files. The skill procedure is still available. |
| `allow_scripts` | A model tool call can run a permitted script in the chosen runtime. | This package offers no script execution. The model can still inspect source if file reading is enabled. |

A skill or plugin inherits each omitted setting from the agent. An explicit `True` or `False` on its factory overrides that setting, including when you clone the agent. These are defaults, so decide which packages to trust before loading them.

```python
from agents import Plugin
from agents.components import Skills

returns = Plugin.from_directory(assets / "plugins/returns", allow_scripts=False)
desk = Agent(name="Returns", plugins=[returns])
body_only = desk.clone(experimental={"components": [Skills(allow_resources=False)]})
```

Directory, ZIP, Git and eager OpenAI imports normally snapshot `references/`, `assets/` and `scripts/` at import time. Keep directories stable during import. Review these files before exposing them to the model. An agent setting affects model access to an existing snapshot. To skip collecting files at the source, pass `allow_resources=False` to the factory and leave script execution off. An agent cannot restore files omitted at import. A factory with `allow_scripts=True` retains the files even if its reader is disabled. Scripts can read staged data and return it in their output.

Read the procedure first or select it in the application. Each follow-up names its own skill, so the model can work with multiple packages in parallel. Use the catalog spelling, including `source:name` when two skills share a name. A handoff to a different revision requires a fresh read. Read the procedure again for new work after starting or resuming a run, even if you reuse a context wrapper. A Realtime agent update starts a new selection scope. The SDK checks pending script approvals against the original catalog and invocation before continuing.

```text
read_skill(skill_name="returns")
read_skill_resource(skill_name="returns", path="references/limits.txt", offset=0)
run_skill_script(skill_name="returns", path="scripts/quote.py", args=["3"])
```

Only a package with readable text adds the shared `read_skill_resource` tool. Use the same `skill_name` as `read_skill` and an exact relative path. Empty paths list up to eight readable entries. Read up to 4,096 characters at a time and continue with `next_offset`. A body-only catalog adds no resource tool. The application can retrieve bytes with `skill.resource_bytes("assets/card.bin")`. Keep confidential files outside the approved folders. For a deferred Markdown reader, supply preapproved files from the same revision with `store.defer(..., resources=files)`, where `files` maps relative paths to bytes. Deferred OpenAI imports support the body only.

### Run scripts from a trusted skill

For a regular `Agent`, explicitly grant a **trusted local directory** permission to run its bundled scripts on your host. This also snapshots the package resources. No script runs during loading or agent construction.

```python
from agents import Agent, Skill

skill = Skill.from_directory("./my-skill", allow_scripts=True)
agent = Agent(name="Assistant", skills=[skill])
```

Review every script and its dependencies before opting in. Host processes run as your account and can access your files and network. They receive model-supplied arguments. Validate those arguments in the scripts, keep secrets out of their output and use an isolated backend for stronger controls. A temporary working directory and an empty starting environment do not provide isolation.

- The SDK recognizes `.py` with the current Python interpreter and `.js`, `.cjs` and `.mjs` with Node.js on PATH. It passes arguments without a shell, requests a 30-second limit for the direct child, and accepts up to 64 KiB of stdout. Use self-contained scripts that do not start background processes. Install required runtimes yourself.
- The temporary directory contains the saved `SKILL.md`, `scripts/`, `references/` and `assets/`. Files created during execution are temporary. Return the intended result on stdout.
- The host shortcut requires an explicit `allow_scripts=True` on a local directory factory and a regular `Agent`. It never applies to subclasses such as `SandboxAgent`, Realtime or remote imports. A configured runtime takes precedence. Removing the agent runtime on a clone can restore the local shortcut. To avoid host execution, set a runtime directly on the skill or enable execution only through `Skills` with an explicit runtime.

Run `uv run python -m examples.components.local_skill` to see a trusted local skill calculate shipping costs using its bundled rate table.

To trust a local collection, grant permission once at the directory boundary.

```python
from agents import Plugin, Skill

skills = Skill.from_directories("./skills", allow_scripts=True)
plugin = Plugin.from_directory("./my-plugin", allow_scripts=True)
agent = Agent(name="Assistant", skills=skills, plugins=[plugin])
```

`Skill.from_directories` reads visible immediate subdirectories containing `SKILL.md`, in sorted order. It ignores directory symlinks and does not search recursively. A malformed skill document raises an error. Set `source=` to distinguish collections with overlapping names. `Plugin.from_directory` uses its existing manifest and `skills/<name>/` validation. Inspect `plugin.skipped` for rejected entries. The execution grant belongs to the plugin as supplied in `plugins=`, including when it has an alias. It covers the scripts of accepted skills only. It does not enable plugin hooks or root-level scripts.

Review the entire collection before opting in and again before loading a changed directory. Both APIs grant execution to **all** supported scripts in the next snapshot, including new files. Set `allowed_scripts` on a runtime to restrict entry points. When a standalone and a plugin skill share a name, their qualified names, snapshots and permissions remain separate.

### Choose an execution environment

`ScriptRuntime` describes how to execute scripts. Pass it to `Skills` as the default or to a factory for an individual override. A runtime by itself grants no permission. Agent-wide `allow_scripts=True` requires a runtime. Git, ZIP, OpenAI and deferred skills also need an explicit runtime to execute anything. Realtime supports reading only.

```python
from agents import Agent, Skill
from agents.components import ScriptRuntime, Skills

# The application supplies the sandbox client and its options.
script_runtime = ScriptRuntime.sandbox(
    client=client,
    options=options,
    command="python3 -I",
    extensions=[".py"],
    runtime_id="reports-v1",
)
reports = Skill.from_directory("./reports")
reference = Skill.from_directory("./reference", allow_scripts=False)
finance = Skill.from_directory(
    "./finance", allow_scripts=True, script_runtime=finance_script_runtime
)
agent = Agent(
    name="Researcher",
    skills=[reports, reference, finance],
    experimental={
        "components": [Skills(catalog="compact", allow_scripts=True, script_runtime=script_runtime)]
    },
)
```

`command="python3 -I"` and `command=["python3", "-I"]` produce the same arguments. The SDK splits a string once with `shlex.split` using POSIX quoting. Quote paths containing spaces or use a list for exact arguments. The SDK runs the command with `shell=False` and appends the script path and each model argument separately.

Here `reports` uses the shared runtime. `reference` remains read-only. `finance` uses a separate application-supplied `finance_script_runtime`. A failed command or an empty allowlist never triggers a retry in another environment. To use a shared runtime only for individually enabled packages, pass `Skills(script_runtime=script_runtime)` without enabling scripts globally.

The SDK discovers supported entry points anywhere under `scripts/` and includes them with the procedure. The model can call `run_skill_script` with the same `skill_name`, exact relative path and an argument list. The SDK checks the registration again before it dispatches. Neither reading the procedure nor inspecting source executes a file. The SDK tracks the pinned snapshot and execution settings internally. Keep the application permission decision independent of the model and conversation history.

- Omit `allowed_scripts` to enable all supported entry points for the trusted skill, including any added when you import a new revision. Pin and review the package before updates. Pass `allowed_scripts=["scripts/report.py"]` to narrow the grant, or `allowed_scripts=[]` to disable it. The list applies to each package independently. Only existing matches are offered. Invalid relative paths and unsupported extensions raise an error.
- Set `needs_approval=True` for actions that require a decision. Inspect the skill name, path and arguments and approve only the intended call. All registrations on one agent share the tool name, so a blanket tool approval can cover other scripts too. Persisted approvals require the same skill and execution policy on restore.
- The sandbox client creates a fresh session for each invocation, independent of any SandboxAgent workspace. The SDK stages the approved package resources, passes the relative path and arguments to the configured command with `shell=False`, requests a 30-second timeout, rejects stdout over 64 KiB, then closes and deletes the session. An explicit allowlist also excludes other files under `scripts/` from the workspace. Include any required helpers.
- Choose a backend and command suitable for untrusted arguments. The client and its options control isolation, credentials, resource limits and network access. Use a dedicated environment without secrets. Never use a command that interprets the arguments as shell code. Scripts can read the staged files and send data to allowed destinations. Change `runtime_id` when the environment or its permissions change.

The [badge example](workflows/badge_approval.py) demonstrates a custom environment. It accepts a reviewed SQL statement, validates the quantity and uses a template from the same snapshot. The SDK supplies the reader and the execution tool. The runner receives the skill snapshot, the relative path, the argument list and a function to recheck access to the active catalog. Call that function before committing an effect after any asynchronous preparation. A custom runner is responsible for validating untrusted arguments, current authorization, isolation, cleanup and model-safe output. Change `runtime_id` when the target or policy changes. Respond to cancellation promptly. The Runner waits for SDK-managed script sessions to finish cleanup, including those used by nested agent tools. A stalled sandbox backend can delay cancellation.

Create a new `BadgeJob` for each operation and keep it through any approval pause. The example records one result in memory and stops repeated attempts on that instance. It cannot deduplicate across process restarts. Use durable application records to reconcile external effects before retrying them. The demo approves its own synthetic batch. A real application needs an independent approval decision.

## Try it with a live model

The examples use the SDK's default model. Model calls incur API charges and require access to the selected model. Responses and tool choices can vary. The examples use the SDK's default tracing and response storage settings. The refund ledger lives in memory and the sandbox session is simulated. No external payment or sandbox service is involved.

Set `OPENAI_API_KEY` in your environment and run the example from the repository root.

```sh
uv run python -m examples.components.standalone
```

Change the module name to try another configuration. Model responses can vary. Use `uv run pytest tests/components` for deterministic checks without a model.

### Did the agent use the skill?

The same question can produce different tool choices. In [standalone.py](standalone.py), look for one of three outcomes.

| Output | What happened | What to check next |
| --- | --- | --- |
| `Skill NOT LOADED` | The model answered with only the catalog entry available. | If this route must always apply the policy, select it in the app. |
| `Skill LOADED on demand` | The model requested the policy and received it in a tool result on a later request. | Check which details the answer asks the customer to provide. |
| `Skill LOADED by the app` | The first request already included the policy in the instructions. | Expect zero reader calls for this skill. |

`ToolAudit` counts reader calls in this example. A call can fail, and a catalog lookup alone does not supply the procedure. The example also checks the model input with `call_model_input_filter` and returns it unchanged. Delivery does not prove the answer followed the procedure. Compare the answer with the short policy printed at the end. In production, keep private skill content out of logs and enforce any required approvals in application code.

### What changes when you compose an agent?

- [Observe a skill reader](tool_audit.py). Move the same skill into a plugin on a clone. Both agents keep the observer. It receives the call ID and phase when the model invokes the reader.
- [Change the loader](skill_sources.py). The plugin and a direct skill both define `status`. Compare Full and Compact with the same audit callback. A refund question should lead to `returns:status` and its processing-time reference. The observer shows which tools ran. Check the procedure and the timing table separately. The app displays approved customer guidance directly from the package even when the model skips the lookup.

### Workflows

Run a workflow from the repository root. Each uses the SDK's default model and synthetic data. The examples print proposals or simulate effects locally.

```sh
uv run python -m examples.components.workflows.venue_handoff
uv run python -m examples.components.workflows.session_planner
uv run python -m examples.components.workflows.incident_updates
```

The first two use the same [conference plugin](assets/plugins/conference/). Compare who chooses the procedure and what the application can verify.

| Workflow | What to look for |
| --- | --- |
| [Route a venue question](workflows/venue_handoff.py) | The welcome desk can hand off the conversation. Only the venue agent has the plugin. Check the handoff and the returned directions separately. |
| [Plan a conference visit](workflows/session_planner.py) | The app selects the sessions procedure. The model can request the [program](assets/plugins/conference/skills/sessions/references/program.json). The app checks the proposed IDs, topics and times against the same snapshot. |
| [Draft incident updates](workflows/incident_updates.py) | Load a [collection](assets/skills/incident/) with `Skill.from_directories`. Each draft gets its own procedure and a fresh conversation. Compare the customer notice with the shift brief. |
| [Quote return shipping](workflows/return_quote.py) | Carry the conversation across two runs and explicitly select the postage skill alongside the plugin policy once the customer supplies the weight. |
| [Approve a badge batch](workflows/badge_approval.py) | Read the batch limit, review a script request and generate an artifact in memory. |
| [Audit a return](workflows/returns_audit.py) | Compare the same refund approval with and without a tool observer. |
| [Follow a refund](workflows/refund.py) | Combine customer preferences, a summary of earlier messages, document search and a deferred order lookup. One `ToolAudit` observes both the skill reader and application functions. |

Run `uv run python -m examples.components.workflows.refund` with a Responses model that supports tool search. Only the simulated reviewer can approve the exact USD 30 refund for order R7. The in-memory ledger records the result. The model may stop before requesting approval. In production, use a durable transaction to prevent duplicate payments across processes.

### Create and use a temporary OpenAI skill

[openai_skills.py](openai_skills.py) creates a skill in the client's OpenAI project. The API key needs permission to create, read and delete skills and run the model. The app uploads a synthetic `SKILL.md`, calls `Skill.from_openai(client, created.id)` and checks the default version. Only the document body contains a random dispatch code. The example checks that the agent read the document and returned the correct code.

```sh
uv run python -m examples.components.openai_skills --create
```

The example briefly polls for the first version because it can become available after the skill itself. The example prints the new skill ID and attempts to delete that ID even if import or inference fails. On cancellation it waits for the pending upload so it can delete the returned ID. A lost response or a forced exit can still leave a skill behind. If deletion is unconfirmed, check the project and remove the temporary skill using its ID. Importing a skill by itself never uploads or deletes anything.

## Choose how a skill reaches your application

An agent consumes a prepared catalog. Your application decides which documents to trust, where credentials live and when to update the catalog. Constructing or cloning an agent never contacts a distribution service.

| Source | Preparation |
| --- | --- |
| A document from a database | `Skill.from_markdown(text)` parses the same frontmatter as `Skill.from_file(path)` and `Skill.from_directory(root)`. Direct construction accepts separate metadata. |
| A CI artifact | Pass bytes to `Skill.from_zip(data)` or `Plugin.from_zip(data)`. Set `expected_sha256=` to verify the original archive against an independently approved digest. |
| A private Git repository | Use an authenticated client or inject a resolver and archive reader. Keep the resulting commit SHA in your release record. |
| An OpenAI skill | Use `await Skill.from_openai(client, skill_id)` with an application-owned `AsyncOpenAI` client. Omitting `version` selects the default version. Use `version="latest"` for the newest upload or a numeric version string to select a specific version. |

ZIP readers accept a root document or a single enclosing directory. Set `subpath=` to select an exact directory in a larger archive. Limits apply to the entire package, including ignored entries. The readers allow up to 1,024 records, 16 MiB of archive bytes and 16 MiB of expanded data. Use stored or deflated regular files with unique, portable relative names. Readers reject links and never extract files, install hooks or grant script execution. Resource reading is on by default. Execution requires an application grant and an explicit runtime for archives. Supply a stable repository-specific `origin=` on custom Git adapters and a supplier-specific `origin=` for ZIP bytes when identical bundles have different owners. A custom Git adapter without an origin gets a per-instance identity. GitHub-compatible adapters include the API base, repository and subpath. OpenAI imports include the configured account namespace and skill ID. Applications must verify the actual tenant, credentials, current grants and MCP endpoints independently. The skill digest covers UTF-8 Markdown. The plugin digest covers the skill catalog and excludes client connections. Inspect `skipped` and review grants separately.

### Read a public skill from GitHub

[github_skill.py](github_skill.py) uses [openai-docs](https://github.com/openai/skills/tree/49f948faa9258a0c61caceaf225e179651397431/skills/.system/openai-docs) to research a support agent upgrade. Run `uv run python -m examples.components.github_skill` on macOS or Linux with Deno 2 on your PATH and an OpenAI API key. The example uses UnixLocalSandboxClient for this reviewed package only. It runs on your machine with host environment inheritance disabled. The example sets the JavaScript runtime permissions. The local backend alone cannot isolate untrusted code. This example uses the SDK default model, the public GitHub API without a token and official OpenAI documentation. GitHub rate limits apply. The examples runner skips it unless you specify `--include-external`.

The model decides whether to read the skill and run a helper. The application supplies the trusted snapshot and allows access to `developers.openai.com:443`. The script obtains the current model ID and guide links. Compare the discovered paths, the requested path, the actual result and the answer. To see the difference between reading and running a script, change the question to ask which fields the model resolution helper returns and how it forms the slug.

### Private repositories and CI

```python
from agents import Plugin, Skill
from agents.components import GitSource

# Supply a dedicated authenticated httpx2.AsyncClient with your enterprise API base URL.
git = GitSource.github(client, "team/operations")
package = await Plugin.from_git(git, ref="release", subpath="packages/returns")
policy = await Skill.from_git(git, ref=package.revision, subpath="policies/refunds")
```

Use an HTTPS API base such as `https://github.example.com/api/v3/`. The GitHub-compatible adapter reads commit, tree and blob data. It refuses redirects and truncated trees. A subpath limits what is selected. The credential can still grant access to the whole repository. For another forge, use `GitSource(resolve=resolve, fetch=fetch)`. The async resolver returns a full commit SHA. The async fetcher receives that SHA and the selected subpath and returns ZIP bytes rooted there. Never put credentials in source labels, refs, URLs or agent instructions.

To prepare a package in CI with the GitHub adapter, use `revision, data = await git.archive(ref, subpath=subpath, resources=True)`. The low-level `archive()` method skips files under `references/`, `assets/` and `scripts/` by default. Review the ZIP bytes and distribute them with the pinned revision and an approved digest. Including scripts in the archive grants no permission to run them.

### Decide when to fetch the body

By default imports are eager. The application controls access to the resulting snapshot. For deferred I/O, see [distribution.py](distribution.py). A `SkillStore` belongs to one tenant, principal and event loop. Keep it and its clients outside the agent and run context. Use a dedicated client per source and account. Keep its endpoint, account and transport configuration stable while requests are in flight. Register a trusted index with `store.defer(...)` or pass `store=store` to `Skill.from_openai`. The OpenAI adapter resolves a concrete version and checks its metadata first. The first authorized read requests that version's ZIP. Registering the same pinned metadata again refreshes the client for future fetches and preserves any in-flight request or cached result. It never uploads a file or enables hosted shell. A deferred skill's `markdown` stays empty. The reader delivers the document to the model through the usual tool result.

Use `with store.activate():` around the entire run, including streamed consumption, Realtime session or checkpoint restoration. The synchronous authorization callback must check current application grants for each origin and revision, including cache hits. For OpenAI entries the origin includes an API and account hash and the skill ID. Keep one consistent authorization policy across a graph. Access failures stop catalog delivery. Use immutable revisions, unique origins and, for custom readers, an approved document digest when available. Concurrent reads share a fetch. A failed read can retry the pinned revision. Refresh by constructing a new snapshot.

A revoked entry blocks the whole active catalog, including requests for a different skill. For a new run, filter a trusted index for the current principal, reload authorized entries and construct a fresh agent. Start a separate conversation when customers change. Never silently remove entries from a pending run because an alias could change owners.

To load a collection, keep an application allowlist of immediate child names and call the existing directory factories in sorted order. Fail on duplicates and missing selections. An empty selection requires no directory access. Check required skill names in `plugin.skills`, required client objects in `plugin.servers` and omissions in `plugin.skipped`. Bind only the expected declaration keys to dedicated connected clients. A missing declaration may have no skipped entry.

Workers restoring skill catalogs need RunState schema 1.30, the same graph and an equivalent authorized index. Rebuild the store from trusted configuration and pass concrete versions on restore. Historical tool outputs can contain previously read documents. Protect saved history and start a new session when the audience changes. Revocation prevents new reads and cannot retract earlier disclosures.
