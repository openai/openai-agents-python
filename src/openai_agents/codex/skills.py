"""Choose which skills an agent can use.

```python
import os
from openai_agents.codex import Agent, LocalEnvironment
from openai_agents.codex.skills import Skill

rain = Skill(
    name="rain-report",
    description="Format a rainfall forecast.",
    content="Include the date and report rainfall in millimeters.",
)
agent = Agent(model=os.environ["OPENAI_MODEL"], skills=[rain])
result = await agent.run("Use $rain-report for Seattle.", environment=LocalEnvironment())
```

Use `skills=[rain, "reports"]` to include skill packages in the `reports`
directory. Pass a path to one `SKILL.md` file to select just that skill.
Relative paths start at the Python process's working directory. Inline
skills use the same `Skill` type as the classic SDK.

With `LocalEnvironment`, the SDK writes inline text to a private file for
the session. Use a directory for skills with supporting files. With a
sandbox or no executor, the model can read the selected instructions
through `skills.read`. The SDK sends the document text and keeps its host
path and supporting files private.

By default, a local workspace uses bundled skills, personal `~/.agents/skills`
and `~/.codex/skills`, and both project directories from the repository root
through the working directory. `CODEX_HOME` overrides `~/.codex`. Without
a local workspace the SDK skips personal and bundled skills. Automatic
legacy discovery requires local read access. An attached sandbox discovers
its own project `.agents/skills`.

- `skills=[...]` replaces discovery. Use `skills=[]` to turn skills off.
- `bundled_skills=False` skips just the bundled skills.
- `include_skill_instructions=False` hides the catalog. Naming `$rain-report`
  still adds the full instructions to the request.
- `disabled_skills=["rain-report", Path("reports/other/SKILL.md")]` blocks
  both skills even when requested by name or path.

A skill can affect model behavior. Only select sources you trust. Disabling
a skill stops new invocations. Earlier requests and skill text stay in
the conversation. The executor keeps its own file permissions. When you
reopen a saved session, supply explicit skills again with `agent.session(...)`.
Workers that predate these options cannot resume sessions stored with them.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openai_agents.classic.sandbox.capabilities import Skill as Skill
    from openai_agents.codex.agent import Agent

    _SkillSource = Skill | Path | str
else:
    # Live sources never round-trip through the saved Agent's Pydantic schema.
    _SkillSource = object

__all__ = ["Skill"]


def __getattr__(name: str) -> Any:
    if name == "Skill":
        from openai_agents.classic.sandbox.capabilities import Skill

        globals()[name] = Skill
        return Skill
    raise AttributeError(name)


def _source(source: _SkillSource) -> str | dict[str, str]:
    if isinstance(source, (Path, str)):
        if not str(source).strip():
            raise ValueError("Skill paths cannot be empty")
        return str(Path(source).absolute())

    from openai_agents.classic.sandbox.capabilities import Skill

    if not isinstance(source, Skill):
        raise TypeError("Expected a Skill or a path to a directory or SKILL.md")
    if (
        not isinstance(source.content, (str, bytes))
        or source.scripts
        or source.references
        or source.assets
        or source.deferred
        or source.compatibility
    ):
        raise ValueError(
            "Inline skills accept name, description and text. Use a directory for files."
        )
    content = source.content.decode() if isinstance(source.content, bytes) else source.content
    return {"name": source.name, "description": source.description, "content": content}


def _selector(selector: str | Path) -> str | Path:
    if isinstance(selector, str) and "/" not in selector and "\\" not in selector:
        if not selector.strip():
            raise ValueError("Disabled skill names cannot be empty")
        return selector.strip()
    path = Path(selector).absolute()
    return path if path.name == "SKILL.md" else path / "SKILL.md"


def _skill_options(agent: Agent) -> dict[str, object]:
    if agent.skills is not None and not isinstance(agent.skills, list):
        raise TypeError("skills must be a list or None")
    if not isinstance(agent.disabled_skills, list):
        raise TypeError("disabled_skills must be a list")
    return {
        "sources": None if agent.skills is None else [_source(s) for s in agent.skills],
        "bundled": agent.bundled_skills,
        "include_instructions": agent.include_skill_instructions,
        "disabled": [
            {"path" if isinstance(s, Path) else "name": str(s), "enabled": False}
            for s in map(_selector, agent.disabled_skills)
        ],
    }
