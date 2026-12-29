# Skills and plugins

A **skill** is a Markdown procedure that an agent can consult when a task calls for it. A **plugin** packages related skills and can declare [MCP servers](mcp.md) for your application to connect to. Use a skill to explain how to handle a return, for example, and a [tool](tools.md) to look up the order or issue a refund. Enforce permissions and business rules in the tool.

## Give an agent a procedure

Save this file as `returns/skills/policy/SKILL.md`. The `name` identifies the skill. The `description` helps the model decide when to read it.

```markdown
---
name: policy
description: Check whether a customer can return an unopened item.
---

Accept unopened items within 30 days of delivery.
If the delivery date is missing, ask for it before deciding.
```

From the directory containing `returns/`, run this example with your [API key](quickstart.md#set-an-openai-api-key).

```python
from agents import Agent, Runner, Skill

policy = Skill.from_directory("returns/skills/policy")
desk = Agent(name="Returns", skills=[policy])

result = Runner.run_sync(desk, "Can I return an unopened item delivered 12 days ago?")
print(result.final_output)
```

By default, the first request includes the skill's name and description. The model can call `read_skill` to get the procedure, then use the 30-day rule to answer. If your application already knows which procedure applies, use this clone in place of `desk` in `Runner.run_sync()` to include the procedure from the first request.

```python
from agents.skills import SkillConfig

config = SkillConfig(selected_skills=["policy"])
returns_desk = desk.clone(skill_config=config)
```

### Choose how the model finds skills

| Goal | Setting | What the model receives |
| --- | --- | --- |
| Let the model choose | `catalog="full"` (default) | Names and descriptions, plus `read_skill` for the full text. |
| Keep the initial listing short | `catalog="compact"` | Names and `read_skill`. Calling `list_skills` to see descriptions costs another round trip and adds the listing to history. |
| Always supply a procedure | `selected_skills=["policy"]` | The full document in the instructions. Other discoverable skills remain in the catalog. |
| Let only the application select a skill | `manual_only=True` on the skill loader | The skill stays hidden unless the application selects it. |

On `Agent` or `SandboxAgent`, set `skill_config` with a [`SkillConfig`](ref/skills/config.md) or a dictionary. Use `clone()` to change `skills`, `plugins` or `skill_config`. Omitting `skill_config` preserves it. A new dictionary replaces **all** settings, so even `{"catalog": "compact"}` can remove a restriction and restore a permission granted at import. Use `config.replace(catalog="compact")` to keep the other settings. Remove obsolete selections and permission names when removing skills.

Keep generated tool names such as `read_skill` distinct from your own tool and handoff names. Skill readers are function tools. With `tool_use_behavior="stop_on_first_tool"`, the run can end with the procedure itself. To stop only after a specific business action, use [`StopAtTools`](agents.md#tool-use-behavior).

## Package skills in a plugin

Add `returns/plugin.json` next to the `skills/` directory you created above.

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.1.0/plugin.schema.json",
  "name": "returns"
}
```

[`Plugin.from_directory()`](ref/plugins/plugin.md) reads the root manifest and looks for `skills/<name>/SKILL.md`. Match the folder name to the skill name. An invalid root manifest raises `UserError`. The SDK can skip individual skills or unsupported entries such as hooks. Check `skipped` and verify each required skill or client explicitly. A missing entry can leave `skipped` empty.

```python
from agents import Agent, Plugin

returns = Plugin.from_directory("returns", allow_scripts=False)
if returns.skipped or "policy" not in {skill.name for skill in returns.skills}:
    raise ValueError("Check the returns plugin before using it.")

desk = Agent(
    name="Returns",
    plugins=[returns],
    skill_config={"selected_skills": ["returns:policy"]},
)
```

You can combine `skills=[...]` and `plugins=[...]` on one agent. The SDK builds one catalog. A unique short name such as `policy` works for application selection. If two packages provide `policy`, use `returns:policy` or `shipping:policy`. The model must use the exact name shown in the catalog. Duplicate qualified names are rejected.

Use `source=` on a standalone skill (default `"standalone"`) or `alias=` on a plugin to distinguish sources. A plugin's alias sets the installed namespace. `plugin.declared_name` retains the manifest name.

### Connect MCP servers

For a skills-only package, omit `mcp.json` and `servers`. To declare a server, add `returns/mcp.json` alongside `plugin.json`. The root object must contain exactly `$schema` and `mcpServers`. Each supported declaration contains only `type` and `url`.

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.1.0/mcp.schema.json",
  "mcpServers": {
    "orders": {
      "type": "streamable-http",
      "url": "https://orders.example.invalid/mcp"
    }
  }
}
```

Replace the example URL with an approved literal HTTPS URL. Pass a connected `MCPServerStreamableHttp` client by declaration name, for example `Plugin.from_directory("returns", servers={"orders": orders_client})`. The client's URL must match the declaration exactly. Configure headers on the client. The SDK skips unsupported or unbound declarations, so check `plugin.skipped` and verify the expected client is in `plugin.servers` before registering the plugin.

Your application chooses the approved endpoints, supplies credentials, controls tool approvals and [manages connections](mcp.md). The SDK doesn't start commands or connect to servers from a manifest.

## Load a snapshot

Load packages from trusted sources before starting the run. The SDK reads a snapshot. To pick up changes, load a new snapshot and create or clone the agent with it.

| Source | How to load it |
| --- | --- |
| Markdown only | `Skill.from_markdown(text)` or `Skill.from_file(path)` reads one document. |
| Directory | `Skill.from_directory(path)` includes supporting files. `Skill.from_directories(root)` scans visible immediate child directories. Use `Plugin.from_directory(path)` for a package. |
| ZIP | Pass a local path or bytes to `Skill.from_zip(...)` or `Plugin.from_zip(...)`. Archives are limited to 16 MiB. |
| Git | Use `await Skill.from_git(git, ref=commit, subpath="skills/policy")` or `await Plugin.from_git(git, ref=commit)`. Create `git` with [`GitSource.github("owner/repo")`](ref/skills/sources.md) or supply a custom source. Pin a reviewed commit. |
| [OpenAI Skills API](https://developers.openai.com/api/docs/guides/tools-skills) | `await Skill.from_openai(skill_id)` imports the default version. Use `version="latest"` or a specific version such as `version="3"`. |

For ZIP imports, you can set `expected_sha256` to the expected digest of the entire archive. For ZIP and Git, omit `subpath` to use the package root. For OpenAI imports, the SDK uses `client=`, then the configured default OpenAI client, then a temporary client. Close any OpenAI or Git clients you supply. See the [skill loaders](ref/skills/skill.md) for the available options.

## Control file access and script execution

After application selection or a successful `read_skill` in the current run, `read_skill_resource` can read supported text files from `references/`, `assets/` and `scripts/`. An empty path lists up to eight paths. An exact relative path returns up to 4,096 characters. Pass `next_offset` as the next `offset` to continue. Application code can read a binary file with `skill.resource_bytes(path)`.

Resource reads are enabled by default. **Scripts are disabled by default.** Restrict the agent and each imported package with `allow_resources` and `allow_scripts`.

- `False` or an empty list denies access. An explicit restriction at either level still applies. Changing agent settings can't recover files omitted during import.
- On a plugin, lists match names within that package. On the agent, use unique short names, qualified names or case-sensitive patterns such as `"returns:*"`. Patterns match the whole qualified name. An unmatched pattern grants nothing. Unknown or ambiguous exact names raise `UserError`.
- Disabling the resource reader doesn't hide files from a script that has access to them. Review the entire package and treat script arguments as untrusted input.

### Run a reviewed script

Give the agent an explicit [`ScriptRuntime`](ref/skills/script_runtime.md) and grant access only to the skills that need it. For example, suppose a reviewed `postage` skill contains `scripts/quote.py`. Supply your configured [sandbox client and options](sandbox/clients.md) to this function.

```python
from agents import Agent, Skill
from agents.skills import ScriptRuntime, SkillConfig


def shipping_agent(client, options):
    runtime = ScriptRuntime.sandbox(
        client=client,
        options=options,
        command=["python"],
        extensions=[".py"],
        allowed_scripts=["scripts/quote.py"],
        runtime_id="shipping-v1",
        needs_approval=True,
    )
    return Agent(
        name="Shipping",
        skills=[Skill.from_directory("postage")],
        skill_config=SkillConfig(allow_scripts=["postage"], script_runtime=runtime),
    )
```

The model can request `run_skill_script` after the application selects the skill or the model reads it. Each approved sandbox execution gets a fresh session. The client and options determine isolation and network access. `allowed_scripts` limits entry points and staged files under `scripts/` for every skill sharing that runtime. A runtime set on the loader takes precedence over the agent default. A runtime alone grants no permission.

!!! warning "Local execution"

    With a regular `Agent`, setting `allow_scripts=True` on a local directory import can run Python or Node.js directly on the host if no runtime is configured. This provides no isolation. For a plugin, that grant covers every accepted skill. List grants, agent-wide grants, ZIP and remote imports, and `SandboxAgent` scripts require an explicit runtime for execution. If removing an agent's runtime would switch scripts to local execution, explicitly disable scripts on the clone or create a new agent after reviewing the local grant.

## Inspect a run and resume approvals

In a [trace](tracing.md), check `turn.skills.instructions` for procedures included in instructions and `turn.skills.read_skill` for the first matching tool result sent to the model after filtering. A tool call alone doesn't show that the model received or followed the procedure. Check the final answer or action separately. Set `diagnostics=True` in `SkillConfig` for `skill_resolution` and `skill_read` spans. Sensitive-data settings control whether the turn records skill names.

For [approval and resume](human_in_the_loop.md#versioning-pending-tasks), restore the same agent graph, selections, package origins, revisions and runtime permissions. Moving a local folder can invalidate a checkpoint. Use unique agent names and a pinned ZIP or Git source with a stable origin across workers. Change `runtime_id` when the execution environment, tenant or permissions change. Verify authorization again before a custom runner performs an action and prevent duplicate effects on retries.

## Other ways to use skills

- [Realtime agents](realtime/guide.md) accept `skills` and `plugins` with full discovery and text reads. They don't accept `skill_config` or execute skill scripts.
- [Sandbox capabilities](sandbox/guide.md#capabilities) can stage skills in a workspace with `Skills` and `load_skill`. Keep workspace and direct skill names distinct.
- [Hosted shell skills](tools.md#hosted-container-shell-skills) mount skills in the shell environment.

Try the [skill examples](https://github.com/openai/openai-agents-python/tree/main/examples/skills) and [plugin examples](https://github.com/openai/openai-agents-python/tree/main/examples/plugins) for complete workflows, including approvals and handoffs.
