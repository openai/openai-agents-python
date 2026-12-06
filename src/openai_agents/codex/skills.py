"""Choose which skills an agent can use.

Set `OPENAI_MODEL` to your model ID and run this in an async context.

```python
import os
from openai_agents.codex import Agent, LocalEnvironment, Skill

rain = Skill(
    name="rain-report",
    description="Format a rainfall forecast.",
    content="Include the date and report rainfall in millimeters.",
)
agent = Agent(model=os.environ["OPENAI_MODEL"], skills=[rain])
result = await agent.run("Use $rain-report for Seattle.", environment=LocalEnvironment())
```

Pass a list or tuple of skills and paths. For example, `skills=[rain, "reports"]`
adds the skill packages from the `reports` directory. To select one skill, pass the
path to its `SKILL.md` file.
Relative paths start at the Python process's working directory.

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
- `include_skill_catalog=False` hides the catalog. Naming `$rain-report`
  still adds the full instructions to the request.
- `disabled_skills=["rain-report", Path("reports/other/SKILL.md")]` blocks
  both skills even when requested by name or path. A bare string selects
  a name. Use `Path("reports")` for a directory with that name.

A skill can affect model behavior. Only select sources you trust. Disabling
a skill stops new invocations. Earlier requests and skill text stay in
the conversation. The executor keeps its own file permissions. When you
resume from a session ID or `result.state`, supply explicit skills again
or pass `skills=[]` to drop them. `Session.resume()` keeps saved restrictions.
When you supply an agent, its skill settings apply to future requests.
Older workers that cannot enforce these settings refuse to resume.
Experimental model steps do not support skill settings.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openai_agents.codex.agent import Agent

__all__ = ["Skill"]


@dataclass(frozen=True, kw_only=True)
class Skill:
    """Inline skill. To include supporting files, pass a directory to `Agent.skills`."""

    name: str
    """Invoke with `$name`. Use 1 to 64 ASCII letters, digits, hyphens or underscores."""

    description: str
    """Tell the model when to use the skill."""

    content: str | bytes
    """Instructions as text or UTF-8 bytes."""


def _source(source: Skill | Path | str) -> str | dict[str, str]:
    if isinstance(source, (Path, str)):
        if not str(source).strip():
            raise ValueError("Skill paths cannot be empty")
        return str(Path(source).absolute())

    if not isinstance(source, Skill):
        raise TypeError("Expected a Skill or a path to a directory or SKILL.md")
    content = source.content.decode() if isinstance(source.content, bytes) else source.content
    if not isinstance(content, str):
        raise TypeError("Skill content must be text or UTF-8 bytes")
    return {"name": source.name, "description": source.description, "content": content}


def _selector(selector: str | Path) -> str | Path:
    if isinstance(selector, str) and "/" not in selector and "\\" not in selector:
        if not selector.strip():
            raise ValueError("Disabled skill names cannot be empty")
        return selector.strip()
    path = Path(selector).absolute()
    return path if path.name == "SKILL.md" else path / "SKILL.md"


def _has_skill_settings(agent: Agent) -> bool:
    return (
        agent.skills is not None
        or bool(agent.disabled_skills)
        or agent.bundled_skills is not None
        or agent.include_skill_catalog is not None
    )


def _skill_options(agent: Agent) -> dict[str, object]:
    if agent.skills is not None and (
        isinstance(agent.skills, (str, bytes)) or not isinstance(agent.skills, Sequence)
    ):
        raise TypeError("Pass skills as a sequence, for example skills=[path]")
    if isinstance(agent.disabled_skills, (str, bytes)) or not isinstance(
        agent.disabled_skills, Sequence
    ):
        raise TypeError("Pass disabled_skills as a sequence of names or paths")
    return {
        "sources": None if agent.skills is None else [_source(s) for s in agent.skills],
        "bundled": agent.bundled_skills,
        "include_instructions": agent.include_skill_catalog,
        "disabled": [
            {"path" if isinstance(s, Path) else "name": str(s), "enabled": False}
            for s in map(_selector, agent.disabled_skills)
        ],
    }
