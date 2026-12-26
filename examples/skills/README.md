# Give an agent a procedure

Run `make sync` at the repository root and configure an OpenAI API key for the live examples. Run `uv run python -m examples.skills.basic` to compare two answers to the same returns question. The first agent decides whether to read the [policy](assets/policy/SKILL.md). Its clone gets the full policy in the first request. The example prints the text available on each request and the final answer. Results vary and model requests incur charges. Use `uv run pytest tests/skills` for offline checks.

```python
from agents import Agent, Skill
from agents.skills import SkillConfig

policy = Skill.from_directory("examples/skills/assets/policy")
desk = Agent(name="Returns", skills=[policy])
compact = desk.clone(skill_config={"catalog": "compact"})
selected = desk.clone(skill_config=SkillConfig(selected_skills=["policy"]))
```

Full discovery includes sorted names and descriptions. Compact lists names and adds a `list_skills` tool. Browsing costs another turn and leaves the listing in history. Both modes allow a direct `read_skill` by the displayed name. An application can select a unique short name or a qualified key like `standalone:policy`. Pass `manual_only=True` to any `Skill.from_*` loader to hide a procedure until the application selects it, for example `Skill.from_directory("shipping", manual_only=True)`. See [plugins](../plugins/README.md) for mixed catalogs.

Omitting `skill_config` retains the settings on a clone. Passing a `SkillConfig` or a dictionary replaces all settings. Even a dictionary containing only `catalog` can restore permissions granted at import. Use `replace()` on your configuration to change individual settings while retaining the others. Pass `None` or `{}` for defaults. Clear selections and exact grants when removing their skills. If removing a default runtime would switch execution to the host, explicitly disable scripts on the clone or construct a new agent after reviewing the host grant.

```python
config = SkillConfig(allow_scripts=False, allow_resources=False)
restricted = desk.clone(skill_config=config)
compact = restricted.clone(skill_config=config.replace(catalog="compact"))
```

## Follow a run

Inspect `turn.skills.instructions` for a selected procedure and `turn.skills.read_skill` for the first dispatch of a matching tool result after filtering. An attempted read can fail, be filtered out or end the run under `stop_on_first_tool`. Use `stop_at_tool_names` to stop only on specific business tools. Enable `diagnostics=True` for `skill_resolution` and `skill_read` spans. When active skills have script files and an execution grant but no execution environment, `skill_resolution.skills_missing_script_runtime` reports their count. Supply a trusted `script_runtime` to run them. Tracing controls still apply. Use ordinary agent hooks for tool events. Verify the resulting action separately.

| Module under `examples.skills` | What to look for |
| --- | --- |
| [local_skill](local_skill.py) | Review the [postage script](assets/postage/scripts/quote.py) first. It runs on your host. Compare the quote with the saved rates. |
| [github_skill](github_skill.py) | Requires Deno 2, GitHub access and a supported Unix host. Review the pinned source and command before enabling its documentation helpers. Check which references and scripts the model actually used. |
| [openai_skills](openai_skills.py) | Pass `--create` to upload a temporary skill, import its pinned version, ask a question and delete the upload. |
| [sandbox_bridge](sandbox_bridge.py) | Compare default capabilities, shell only and an empty set with a simulated session. Workspace staging via `agents.sandbox.capabilities.Skills` remains separate. Avoid overlapping names. |
| [workflows.incident_updates](workflows/incident_updates.py) | Each audience gets its own procedure and draft. |
| [workflows.refund](workflows/refund.py) and [workflows.returns_audit](workflows/returns_audit.py) | Compare approval, rejection and hook output against a simulated ledger. |
| [workflows.badge_approval](workflows/badge_approval.py) | Check the approved operation and the resulting badge separately. |

## Limit what the model can do

Factories load snapshots before the run. Start the Markdown document with a `---` block containing `name` and `description`. Leading blank lines are ignored when parsing metadata and retained in the document. `from_markdown` and `from_file` read one document. `from_directory` also inspects `assets/`, `references/` and `scripts/`. `from_directories` imports visible immediate children. Use `Skill.from_zip("shipping.zip")` with a local file path (`str` or `Path`) or pass ZIP bytes directly. Archives are limited to 16 MiB. For Git, await `from_git` with a `GitSource`. For both ZIP and Git imports of skills and plugins, omit `subpath` or pass `None` or `""` for the package root. For public repositories, `GitSource.github("openai/skills")` opens one anonymous client per import and closes it when the import ends. For authentication or GitHub Enterprise, use `GitSource.github("owner/repo", client=client)` with a dedicated HTTPS API client. Close any clients you supply after import. The application owns source authorization and caching.

Use `await Skill.from_openai(skill_id)` to import the default version of an existing OpenAI skill. Pass `version="latest"` or a version number as a string to select another version. The import uses `client=` when supplied, then the client configured with `set_default_openai_client()`. If neither is set, the SDK creates a temporary client using the SDK default key or the OpenAI client library defaults. The SDK closes only the temporary client.

After selection or a read in the current run, `read_skill_resource` lists up to eight text paths for an empty path or returns up to 4,096 characters from an exact relative path. Continue at `next_offset`. Application code can use `resource_bytes` for binary files. Omitted files cannot be recovered by another setting. Disabling the reader does not protect staged data from a script.

Scripts are disabled by default. Trust the package and review every executable before granting access. Only a regular `Agent` with an explicit `allow_scripts=True` on the original local directory import can run Python or Node on the host without a supplied runtime. This is **not isolation**. All agent-wide grants need a `script_runtime`. Remote, ZIP and sandbox scripts need an explicit runtime. Realtime supports Full discovery and text reads only.

A factory runtime takes precedence. `ScriptRuntime.allowed_scripts` limits both entry points and staged files under `scripts/` across every skill sharing it. Restrict skills separately. Treat arguments as untrusted. Use `needs_approval=True` to interrupt before execution. A custom runner should repeat its access check and enforce current application authorization at the point of effect. For `ScriptRuntime.sandbox`, the client, options and command define isolation. Each call uses a dedicated session.

## Restore an approval

Restore with the same authorized graph, unique agent names, sources, settings and revisions. Use an equivalent clone for any preselection. Local paths are part of identity, so relocating identical files can invalidate a checkpoint. For portable snapshots use the same pinned ZIP or Git import and a stable trusted origin. Never bypass a mismatch. Skill checkpoints require a reader supporting RunState 1.30.

A runtime ID represents an application promise. Rotate it when changing privileges, tenant, interpreter, backend settings or runner behavior. The built-in local runtime cannot attest to host equivalence. Keep workers in the same trust domain or supply an explicit versioned runtime. Authorize the destination before restore, recheck permission immediately before an effect and deduplicate business operations across retries.
