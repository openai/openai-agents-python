# Combine plugin skills with direct skills

From the repository root, run `make sync` and configure an OpenAI API key. Run `uv run python -m examples.plugins.basic` to try the [returns package](assets/returns/plugin.json) alone and then with shipping. Expect `returns:status`, `shipping:status` and `policy`. The program prints the procedures returned by the reader and the model's answers. Live calls incur charges. Use `uv run pytest tests/plugins` for offline checks.

```python
from agents import Agent, Plugin, Skill

returns = Plugin.from_directory("examples/plugins/assets/returns", allow_scripts=False)
if returns.skipped or not {"policy", "status"} <= {s.name for s in returns.skills}:
    raise ValueError("Check the returns package")
shipping = Skill.from_directory("examples/skills/assets/status", source="shipping")
desk = Agent(name="Support", skills=[shipping], plugins=[returns])
selected = desk.clone(skill_config={"selected_skills": ["returns:policy"]})
```

A single catalog covers both inputs. The model uses exact display names. The application can always qualify a selection, even when a name is unique. Duplicate qualified identities fail before a run. Check `turn.skills.instructions` for application selection and `turn.skills.read_skill` for delivery after model discovery. Inspect the operation and final answer to verify compliance.

| Module under `examples.plugins` | Expected behavior |
| --- | --- |
| [skills_and_plugins](skills_and_plugins.py) | Compare Full and Compact. Look for the refund procedure and the timing reference before accepting an estimate. |
| [workflows.return_quote](workflows/return_quote.py) | Combines policy and postage. Review the [local script](../skills/assets/postage/scripts/quote.py) before running it on your host. |
| [workflows.session_planner](workflows/session_planner.py) | Checks an itinerary against the packaged program. |
| [workflows.venue_handoff](workflows/venue_handoff.py) | Only the venue agent receives the directions catalog. |

## Trust and permissions

Use a trusted stable directory, ZIP or pinned Git source. Pass a local file path (`str` or `Path`) to `Plugin.from_zip("returns.zip")` or supply ZIP bytes directly. Archives are limited to 16 MiB. The SDK validates the Agent Plugins 1.1.0 root manifest and scans immediate `skills/<name>/SKILL.md` entries. Check `skipped` for unsupported or invalid optional entries, including executable hooks. Check required outputs separately before combining packages. A missing declaration can leave `skipped` empty. Compare approved revisions with `declared_name` and the trusted source. The installed name, set with `alias=`, controls the catalog namespace.

For `mcp.json`, supply connected `MCPServerStreamableHttp` clients in `servers=` keyed by declaration name. Only literal HTTPS URLs matching the application's client and the `streamable-http` type are supported. The application owns credentials, connections, approvals and cleanup. Omit clients for a skills-only import. Filter by client identity and verify required clients before registration. A client supplied directly and through a plugin is discovered once.

`allow_resources` and `allow_scripts` each accept booleans, lists or `None`. A plugin list matches local names within that package. An agent list accepts unique short names or qualified keys and matches case-sensitive shell globs against the whole qualified key. For example, `["returns:*", "shipping:estimate"]` covers the returns namespace and one shipping skill. Use `*:status` for all status procedures. Unknown or ambiguous exact keys fail. The error identifies the field and zero-based index. Use `alias=` for plugins and `source=` for standalone skills to distinguish duplicate names. An unmatched glob grants nothing. An empty list or `False` denies all. Explicit restrictions at either level apply. Review new matches after updates.

Resources default to enabled and scripts to disabled. Supplying a runtime alone grants nothing. List grants never select the host shortcut. If you narrow `allow_scripts=True` to a list, supply a trusted `script_runtime` to keep the selected scripts executable. See [skill execution and restore](../skills/README.md) before enabling scripts or resuming an approval.
