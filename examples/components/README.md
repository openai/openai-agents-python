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

A superseded lookup cannot initiate a new answer through the SDK's WebSocket transport. Custom transports own any response they defer after accepting an output. Earlier tool results may remain in shared conversation history. Start a separate session if the next agent must have no access to that history.

## Observe calls without taking control

`ToolAudit` observes `FunctionTool` invocations that the Runner dispatches for this agent. These include the direct skill readers, the sandbox's `exec_command` and MCP tools that the SDK wraps as functions when your application connects to a server. The server can be remote.

The sandbox's `apply_patch` uses `CustomTool` and produces no `ToolAudit` events. Use run or agent hooks to observe that path. Server-side actions in hosted MCP also fall outside this observer's scope.

Each `ToolAudit` receives a `ToolEvent` with a phase, agent name, tool name and call ID. The callback receives no arguments or results from the observed tool. Use a fast synchronous callback. Multiple observers run in registration order alongside the existing hook system. An ordinary exception from one observer does not stop the next or repeat a tool action.

A start event indicates invocation. An end event can include a call whose error was converted to a tool result. Cancellation or a propagated error may leave a start without an end. An approval denial prevents invocation. Use the payment service's own records to establish whether money moved. A parent observer does not automatically subscribe to the internal calls of a nested agent.

For every run you might save and restore, give agents stable, unique names. Route a saved run to the same agent graph and skill revision that created it. For agents that share a name, `RunState` checks the skill snapshot and the declared paths from the starting agent. Use distinct route names even for conditionally disabled siblings on those paths. Declare each target directly or with `handoff(target)`. When a custom handoff returns an agent outside the declared graph, the SDK refuses to save if name-based restoration could lose or substitute the active agent's components. The same requirement applies to an active parent whose tool invokes an agent with components. Give these parents distinct names so the SDK can verify the binding before saving. A changed body can invalidate a checkpoint even if agent order stays the same. `RunState` rejects ties that leave skill or observer ownership ambiguous. Finish saved runs on the original configuration. A completed read remains part of history unless filtered. A pending direct reader request cannot be resumed against a new catalog. The application supplies the callbacks again when rebuilding the agents.

An approval covers the proposed call. Keep the approved effect in a trusted application record. Before writing, compare the current grant, amount, currency, destination and operation ID against that record. Request a fresh decision if the effect changed. Enforce idempotency at the service that performs the write, including retries of a saved run. See [the local refund example](returns_audit.py).

When Runner tracing is enabled, the `component_resolution` child span reports the number of plugins and observers and the loader selection for the active agent. The loader labels distinguish the default, an explicit built-in and a replacement. Each activation, including a resumed run, gets its own summary. It contains no skill text or application identifiers. Other spans, tool results and saved history may contain sensitive data. Apply the appropriate tracing and retention settings to the whole run.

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

A procedure may refer to a file such as `references/limits.txt`. In the [package example](package.py), the application selects a small set of files and takes an in-memory snapshot. Only the selected document includes its revision. The optional `read_skill_resource` function tool checks the revision against the active agent's documents. It looks up exact relative names in the snapshot. Model input never becomes a host file path. The revision identifies content and is not a permission grant. Treat every registered text file as visible to the model. Supply bytes for application-only assets. To continue a long file, pass the same revision and path with the returned `next_offset` until it is null.

Reading a script has no side effects. An application can register a separate operation when it trusts the exact program, its template, the requested inputs and the execution environment. The example runs one fixed SQL statement against a new in-memory database. A change to the package or batch size gives the operation a different tool name. The app also checks the grant at dispatch. These are application tools built on the SDK's normal approval mechanism. Registering a skill alone installs neither a filesystem reader nor a command runner.

Create a new `BadgeJob` for each operation and keep it through any approval pause. The example records one result in memory and stops repeated attempts on that instance. It cannot deduplicate across process restarts. Use durable application records to reconcile external effects before retrying them. The demo approves its own synthetic batch. A real application needs an independent approval decision.

## Try it with a live model

The examples use `gpt-6.3-astra` from `examples/components/__init__.py`. Model calls incur API charges and require an account with access to this model. Responses and tool choices can vary. The examples disable tracing and use the default response storage settings. The refund ledger lives in memory and the sandbox session is simulated. No external payment or sandbox service is involved.

Each module checks for `OPENAI_API_KEY` and the `OPENAI_API_KEY_SOURCE=service-account` marker before starting. Use a shell that loads the service account key and sets the marker together. The marker alone cannot verify a credential's origin. Run the following command from the repository root.

```sh
/bin/zsh -ic '
  [[ "${OPENAI_API_KEY_SOURCE:-}" == "service-account" ]] || exit 78
  uv run python -m examples.components.standalone
'
```

Replace `standalone` with `skill_sources`, `returns_audit`, `sandbox_bridge` or `package` to explore the other component combinations. Use `uv run pytest tests/components` for deterministic checks without a model.

### Create and use a temporary OpenAI skill

[openai_skills.py](openai_skills.py) creates a skill in the client's OpenAI project. Use a service account that can create, read and delete skills and run the model. The app uploads a synthetic `SKILL.md`, calls `Skill.from_openai(client, created.id)` and checks the default version. Only the document body contains a random dispatch code. The example checks that the agent read the document and returned the correct code.

```bash
/bin/zsh -ic '
  [[ "${OPENAI_API_KEY_SOURCE:-}" == "service-account" ]] || exit 78
  uv run python -m examples.components.openai_skills --create
'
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

ZIP readers accept a root document or a single enclosing directory. Set `subpath=` to select an exact directory in a larger archive. Limits apply to the entire package, including ignored entries. The readers allow up to 1,024 records, 16 MiB of archive bytes and 16 MiB of expanded data. Use stored or deflated regular files with unique, portable relative names. Readers reject links and never extract files, install hooks or grant script execution. Only the skill documents and supported plugin declarations affect the snapshot. The skill digest covers UTF-8 Markdown. The plugin digest covers the skill catalog and excludes client connections. Inspect `skipped` and review grants separately.

### Read a public skill from GitHub

[github_skill.py](github_skill.py) loads [define-goal](https://github.com/openai/skills/blob/49f948faa9258a0c61caceaf225e179651397431/skills/.curated/define-goal/SKILL.md) from a fixed commit of `openai/skills`. Run `uv run python -m examples.components.github_skill` in the service-account shell described above. It uses the public GitHub API without a token, so unauthenticated rate limits apply. The examples runner skips it unless you include external services with `--include-external`. Review the Markdown before changing the commit.

The agent drafts a measurable goal from the user's request. Importing the Markdown gives the agent a procedure. Any goal-management tools mentioned in that procedure remain unavailable unless the application supplies them separately.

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

Workers restoring versioned catalogs need RunState schema 1.30, the same graph and an equivalent authorized index. Rebuild the store from trusted configuration and pass concrete versions on restore. Historical tool outputs can contain previously read documents. Protect saved history and start a new session when the audience changes. Revocation prevents new reads and cannot retract earlier disclosures.
