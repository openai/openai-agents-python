# Agent components

A component adds a reusable behavior to an agent. Imagine a support team with two requirements. The agent should consult the team's returns procedure when it needs it. The team should also be able to observe function calls without changing what the agent can do.

```python
from pathlib import Path

from agents import Agent
from agents.components import Skill
from agents.experimental.components import SkillLoader, ToolAudit

root = Path("examples/components")
policy = Skill.from_directory(root / "returns/skills/policy")
support = Agent(
    name="Support",
    instructions="Help customers with their orders.",
    skills=[policy],
    experimental={"components": [ToolAudit(emit=print)]},
)
```

For direct skills alone, use `Agent(name="Support", skills=[policy])`. You only need `Skill` from `agents.components`. The optional `experimental` settings and imports under `agents.experimental` may change as we learn how applications combine components. You can annotate a reusable settings dictionary with `ExperimentalAgentConfig` from `agents.experimental`.

Here the **skill** is the procedure, the **loader** makes that procedure available, and the **observer** receives notifications. The SDK supplies the loader because the agent has a skill. The application still decides which actions to expose, which orders the caller may access and when a refund needs approval.

## Choose a configuration point

| What you want to add | Where it belongs | What the SDK does |
| --- | --- | --- |
| An action such as looking up an order | `tools` | Exposes a callable with its existing checks and approval requirements. |
| A reusable Markdown procedure | `skills` | Advertises its name and description and supplies a reader. |
| A trusted package of skills and optional MCP declarations | `plugins` | Adds its procedures to the same catalog and uses only explicitly bound clients. |
| A discovery strategy or an observer | `experimental["components"]` | Selects one loader and combines independent observers. |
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
from agents.experimental.components import ToolEvent

events: list[ToolEvent] = []
compact = support.clone(
    experimental={"components": [SkillLoader(catalog="compact"), ToolAudit(emit=events.append)]},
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
            SkillLoader(selected_skills=["standalone:policy"]),
            ToolAudit(emit=print),
        ]
    },
)
result = await Runner.run(chosen, "Can I return my jacket?")
```

A manual-only skill stays out of automatic discovery and ordinary reader dispatch. Quoting a name cannot select it. Only take selections from authorized application state. Short names must be unique across the whole catalog. The qualified form works even for a unique name. Unknown or ambiguous choices raise an error. Selecting a deferred document triggers its authorized read before inference. A selected procedure consumes input tokens on every request. Keep it short and protect instructions like other sensitive input.

### When two skills have the same name

```python
returns = Skill.from_directory(root / "returns/skills/status", source="returns")
shipping = Skill.from_directory(root / "shipping/skills/status", source="shipping")
desk = support.clone(skills=[policy, returns, shipping])
```

With only one status procedure its name is `status`. With both, the choices are `returns:status` and `shipping:status`. An ambiguous request returns the choices without delivering either document. The unrelated `policy` name stays short. Choose distinct source labels for duplicate names. The label identifies an application-selected source and never selects a filesystem location.

## Load a plugin into a text or voice agent

A plugin groups procedures and connection declarations. It supplies data to an agent. The application chooses which local packages to trust and which clients they can use. A plugin cannot register Python components.

```python
from pathlib import Path

from agents import Agent
from agents.components import Plugin, Skill
from agents.realtime import RealtimeAgent, RealtimeRunner

root = Path("examples/components")
package = Plugin.from_directory(root / "returns")
if package.skipped:
    raise ValueError(package.skipped)
delivery = Skill.from_directory(root / "shipping/skills/status", source="shipping")

chat = Agent(name="Orders", skills=[delivery], plugins=[package])
voice = RealtimeAgent(name="Orders", skills=[delivery], plugins=[package])
runner = RealtimeRunner(voice)
```

The [returns manifest](returns/plugin.json) uses the [Agent Plugins 1.1.0 format](https://agent-plugins.org/specification). Choose a trusted directory that stays unchanged during inspection. The SDK validates the root manifest locally and reads each immediate `skills/<name>/SKILL.md` using the same frontmatter subset as standalone skills. An invalid manifest raises `UserError`. Invalid individual skills and unsupported entries appear in `package.skipped`. Symlink entries, executable hooks and extension behavior are unsupported. Check required entries before starting a run.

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

In a Runner trace, look for `skill_delivery` under the turn that sent a procedure to the model. Its `skills` list identifies each procedure by `source:name` and shows how it reached the model input.

| `via` | What reached the model input |
| --- | --- |
| `read_skill` | A successful tool result matched by call ID and content after input filtering. The Runner reports the first dispatch that preserves the complete result as a string or in one `input_text` block. |
| `instructions` | The complete procedure selected by the application was present in the instructions for this turn. No reader call is necessary. |

For example, a `read_skill` span in the first turn followed by `skill_delivery` for `returns:status` in the second turn means the Runner passed that result to the model adapter. A stopped run or a filter that removes the document can leave only the tool span. The delivery span describes an SDK dispatch attempt. It cannot confirm provider receipt or whether the answer followed the procedure. The Runner tracks new reads within one invocation. Replayed history from a previous run or checkpoint does not establish a new read.

The delivery span omits documents and arguments. `RunConfig(trace_include_sensitive_data=False)` also omits skill identifiers and keeps the delivery routes. Other spans, tool results and saved history may contain sensitive data.

To diagnose configuration or loading issues, enable `SkillLoader(diagnostics=True)`. This adds `component_resolution` on activation of an agent with this loader and a nonempty skill catalog. It also adds `skill_read` events for selection, requests, unknown or ambiguous names, access denial, fetching, sharing an in-flight load, cache hits and result length. Disabling tracing suppresses these spans.

For every run you might save and restore, give agents stable, unique names. Route a saved run to the same agent graph and skill revision that created it. For agents that share a name, `RunState` checks the skill snapshot and the declared paths from the starting agent. Use distinct route names even for conditionally disabled siblings on those paths. Declare each target directly or with `handoff(target)`. When a custom handoff returns an agent outside the declared graph, the SDK refuses to save if name-based restoration could lose or substitute the active agent's components. The same requirement applies to an active parent whose tool invokes an agent with components. Give these parents distinct names so the SDK can verify the binding before saving. The checkpoint checks the entire catalog, including local documents, selected entries, resources and known suppliers. Editing even an unrelated document can invalidate a pending approval. Restore the original configuration or start a new decision. Preserve the original local file paths. Restore pre-change prototype checkpoints on their original worker version. `RunState` rejects ties that leave skill or observer ownership ambiguous. Finish saved runs on the original configuration. A completed read remains part of history unless filtered. A pending direct reader request cannot be resumed against a new catalog. The application supplies the callbacks again when rebuilding the agents.

An approval covers the proposed call. Keep the approved effect in a trusted application record. Before writing, compare the current grant, amount, currency, destination and operation ID against that record. Request a fresh decision if the effect changed. Enforce idempotency at the service that performs the write, including retries of a saved run. See [the local refund example](returns_audit.py).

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

For an approved directory, set `resources=True` on `Skill.from_directory` or `Plugin.from_directory`. The same flag works on ZIP and Git imports and eager OpenAI imports. Keep the directory stable while loading. All files under `references/`, `assets/` and `scripts/` are snapshotted with the document. Review them before opting in. The model can request recognized UTF-8 text formats such as Markdown, plain text, JSON, SQL and Python source. It cannot execute a script by reading it.

```python
from agents.components import Plugin

returns = Plugin.from_directory(root / "returns", resources=True)
desk = Agent(name="Returns", plugins=[returns])
```

Only a package with readable text adds the shared `read_skill_resource` tool. It uses the package ID from the procedure and an exact relative path. Empty paths list up to eight readable entries. Read up to 4,096 characters at a time and continue with `next_offset`. A body-only catalog adds no resource tool. The application can retrieve bytes with `skill.resource_bytes("assets/card.bin")`. Keep confidential files outside the approved folders. For a deferred Markdown reader, supply preapproved files from the same revision with `store.defer(..., resources=files)`, where `files` maps relative paths to bytes. Deferred OpenAI imports support the body only.

A procedure may refer to a file such as `references/limits.txt`. For a custom allowlist instead of the shared reader, see the [package example](package.py). There the application selects a small set of files and takes an in-memory snapshot. Only the selected document includes its revision. The optional `read_skill_resource` function tool checks the revision against the active agent's documents. It looks up exact relative names in the snapshot. Model input never becomes a host file path. The revision identifies content and is not a permission grant. Treat every registered text file as visible to the model. Supply bytes for application-only assets. To continue a long file, pass the same revision and path with the returned `next_offset` until it is null.

Reading a script has no side effects. An application can register a separate operation when it trusts the exact program, its template, the requested inputs and the execution environment. The example runs one fixed SQL statement against a new in-memory database. A change to the package or batch size gives the operation a different tool name. The app also checks the grant at dispatch. These are application tools built on the SDK's normal approval mechanism. Registering a skill alone installs neither a filesystem reader nor a command runner.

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
- [Follow a refund](refund_workflow.py). The application supplies customer preferences, summarizes an earlier exchange and exposes document search and a deferred order lookup. The skill describes the procedure. One `ToolAudit` observes both the skill reader and the application functions. Remove `experimental` to disable the audit while keeping the skill and approval requirement.

The combined workflow uses a Responses model with tool search. Only the simulated reviewer can approve the exact USD 30 refund for order R7. The in-memory ledger records the result. The model may stop before requesting approval. In production, use a durable transaction to prevent duplicate payments across processes.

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

ZIP readers accept a root document or a single enclosing directory. Set `subpath=` to select an exact directory in a larger archive. Limits apply to the entire package, including ignored entries. The readers allow up to 1,024 records, 16 MiB of archive bytes and 16 MiB of expanded data. Use stored or deflated regular files with unique, portable relative names. Readers reject links and never extract files, install hooks or grant script execution. Resource files are opt-in. Supply a stable repository-specific `origin=` on custom Git adapters and a supplier-specific `origin=` for ZIP bytes when identical bundles have different owners. A custom Git adapter without an origin gets a per-instance identity. GitHub-compatible adapters include the API base, repository and subpath. OpenAI imports include the configured account namespace and skill ID. Applications must verify the actual tenant, credentials, current grants and MCP endpoints independently. The skill digest covers UTF-8 Markdown. The plugin digest covers the skill catalog and excludes client connections. Inspect `skipped` and review grants separately.

### Read a public skill from GitHub

[github_skill.py](github_skill.py) uses [openai-docs](https://github.com/openai/skills/tree/49f948faa9258a0c61caceaf225e179651397431/skills/.system/openai-docs) to research a support agent upgrade. Run `uv run python -m examples.components.github_skill` with Deno 2 on your PATH and an OpenAI API key. This example uses the SDK default model, the public GitHub API without a token and official OpenAI documentation. GitHub rate limits apply. The examples runner skips it unless you specify `--include-external`.

The app selects the procedure up front, so look for `via="instructions"` in the delivery trace. Loading the skill with `resources=True` makes the bundled files available for reading. It grants no execution permission. The app registers a single lookup tool without arguments. It downloads the latest model guide and checks the SHA-256 digest of `scripts/resolve-latest-model-info.js` before running that helper with Deno. The helper reads a temporary copy of the guide without network access or application credentials. The app fetches the linked migration and prompting guides from the official API docs. Compare the printed links with the recommendation. Review the script before updating the pinned commit or digest.

### Private repositories and CI

```python
from agents.components import Plugin, Skill
from agents.components.sources import GitSource

# Supply a dedicated authenticated httpx2.AsyncClient with your enterprise API base URL.
git = GitSource.github(client, "team/operations")
package = await Plugin.from_git(git, ref="release", subpath="packages/returns")
policy = await Skill.from_git(git, ref=package.revision, subpath="policies/refunds")
```

Use an HTTPS API base such as `https://github.example.com/api/v3/`. The GitHub-compatible adapter reads commit, tree and blob data. It refuses redirects and truncated trees. A subpath limits what is selected. The credential can still grant access to the whole repository. For another forge, use `GitSource(resolve=resolve, fetch=fetch)`. The async resolver returns a full commit SHA. The async fetcher receives that SHA and the selected subpath and returns ZIP bytes rooted there. CI can call `await git.archive(ref, subpath=subpath)` once, approve the bytes and distribute them internally with their revision. Never put credentials in source labels, refs, URLs or agent instructions.

### Decide when to fetch the body

By default imports are eager. The application controls access to the resulting snapshot. For deferred I/O, see [distribution.py](distribution.py). A `SkillStore` belongs to one tenant, principal and event loop. Keep it and its clients outside the agent and run context. Use a dedicated client per source and account. Keep its endpoint, account and transport configuration stable while requests are in flight. Register a trusted index with `store.defer(...)` or pass `store=store` to `Skill.from_openai`. The OpenAI adapter resolves a concrete version and checks its metadata first. The first authorized read requests that version's ZIP. Registering the same pinned metadata again refreshes the client for future fetches and preserves any in-flight request or cached result. It never uploads a file or enables hosted shell. A deferred skill's `markdown` stays empty. The reader delivers the document to the model through the usual tool result.

Use `with store.activate():` around the entire run, including streamed consumption, Realtime session or checkpoint restoration. The synchronous authorization callback must check current application grants for each origin and revision, including cache hits. For OpenAI entries the origin includes an API and account hash and the skill ID. Keep one consistent authorization policy across a graph. Access failures stop catalog delivery. Use immutable revisions, unique origins and, for custom readers, an approved document digest when available. Concurrent reads share a fetch. A failed read can retry the pinned revision. Refresh by constructing a new snapshot.

A revoked entry blocks the whole active catalog, including requests for a different skill. For a new run, filter a trusted index for the current principal, reload authorized entries and construct a fresh agent. Start a separate conversation when customers change. Never silently remove entries from a pending run because an alias could change owners.

To load a collection, keep an application allowlist of immediate child names and call the existing directory factories in sorted order. Fail on duplicates and missing selections. An empty selection requires no directory access. Check required skill names in `plugin.skills`, required client objects in `plugin.servers` and omissions in `plugin.skipped`. Bind only the expected declaration keys to dedicated connected clients. A missing declaration may have no skipped entry.

Workers restoring skill catalogs need RunState schema 1.30, the same graph and an equivalent authorized index. Rebuild the store from trusted configuration and pass concrete versions on restore. Historical tool outputs can contain previously read documents. Protect saved history and start a new session when the audience changes. Revocation prevents new reads and cannot retract earlier disclosures.
