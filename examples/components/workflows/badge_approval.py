"""Read a package rule and approve one local, template-based badge job."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field

from agents import Agent, Runner, ToolCallOutputItem
from agents.components import Skill
from agents.experimental.components import ScriptRuntime
from examples.components import ASSETS
from examples.components.tool_audit import report_skill_read

SCRIPT = "scripts/render.sql"
LAYOUT = "assets/badge.txt"
QUERY = "SELECT replace(:layout, '{count}', :count)"


async def render(query: str, layout: str, count: int) -> str:
    """Allow one reviewed statement in a fresh in-memory database."""
    if query != QUERY:
        raise ValueError("Review the changed badge statement before running it.")
    with closing(sqlite3.connect(":memory:")) as db:
        return str(db.execute(query, {"layout": layout, "count": count}).fetchone()[0])


@dataclass
class BadgeJob:
    """Keep one job through the approval and any retries in this process."""

    allowed: bool = False
    events: list[str] = field(default_factory=list)
    artifact: bytes | None = field(default=None, repr=False)

    async def execute(
        self,
        skill: Skill,
        path: str,
        args: list[str],
        check_access: Callable[[], None],
    ) -> str:
        if not self.allowed or self.events or path != SCRIPT or args != ["3"]:
            return "Unavailable."
        count = int(args[0])
        query = skill.resource_bytes(path).decode().strip()
        layout = skill.resource_bytes(LAYOUT).decode().strip()
        if layout.count("{count}") != 1 or len(layout) > 256:
            return "Invalid template."
        self.events.append("started")
        try:
            output = await asyncio.wait_for(render(query, layout, count), timeout=2)
            if output != layout.replace("{count}", str(count)):
                raise ValueError("Unexpected artifact.")
            # Access may have changed during the await. Check again before publishing the file.
            check_access()
            self.artifact = output.encode()
        except asyncio.TimeoutError:
            self.events.append("timeout")
            return "Timed out."
        except asyncio.CancelledError:
            self.events.append("cancelled")
            raise
        except Exception:
            self.events.append("failed")
            return "Failed."
        self.events.append("completed")
        return "Created badge.txt"


async def main() -> None:
    job = BadgeJob(allowed=True)
    # This optional runtime limits the job to one SQL statement and requires approval.
    # Use allow_scripts=True on a trusted local directory for ordinary Python or Node scripts.
    script_runtime = ScriptRuntime(
        runner=job.execute,
        runtime_id="three-badges-v1",
        extensions=(".sql",),
        allowed_scripts=[SCRIPT],
        needs_approval=True,
    )
    # Give this skill its own runtime, even when the agent has a different default.
    skill = Skill.from_directory(
        ASSETS / "skills/badges", allow_scripts=True, script_runtime=script_runtime
    )
    agent = Agent(
        name="Events",
        skills=[skill],
    )
    print("The model can check batch limits. Rendering three badges requires approval.")
    result = await Runner.run(agent, "Create a batch of three event badges.")
    report_skill_read(result, skill)
    rules = skill.resource_bytes("references/limits.txt").decode()
    checked = any(
        isinstance(item, ToolCallOutputItem)
        and isinstance(item.output, str)
        and json.dumps(rules) in item.output
        for item in result.new_items
    )
    print("Batch limit returned by the reader." if checked else "No batch limit returned.")
    if result.interruptions:
        # Resume the interrupted run with the approval decision so the model keeps its prior work.
        state = result.to_state()
        for request in state.get_interruptions():
            if (
                checked
                and request.tool_name == "run_skill_script"
                and json.loads(request.arguments or "{}")
                == {"script_id": script_runtime.script_id(skill), "path": SCRIPT, "args": ["3"]}
            ):
                print("The simulated reviewer approved the three-badge job.")
                state.approve(request)
            else:
                state.reject(request)
        result = await Runner.run(agent, state)
    if job.artifact is not None:
        print(f'Generated badge.txt in memory - "{job.artifact.decode()}"')
    elif job.events:
        print(f"Renderer stopped - {job.events[-1]}. No badge was created.")
    else:
        print("The renderer did not run.")
    print(
        "Still waiting for approval."
        if result.interruptions
        else f"Model answer - {result.final_output}"
    )


if __name__ == "__main__":
    asyncio.run(main())
