"""Bind trusted, in-memory skill files and one optional, approval-gated operation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, replace
from typing import Any

from agents import Agent, FunctionTool, RunConfig, Runner, ToolCallOutputItem
from agents.components import Skill
from agents.decorators import tool
from agents.tool_context import ToolContext
from examples.components.tool_audit import report_skill_read

SCRIPT = "scripts/render.sql"
LAYOUT = "assets/badge.txt"
QUERY = "SELECT replace(:layout, '{count}', :count)"
PAGE = 1024


@dataclass(frozen=True)
class Package:
    """An application-approved snapshot. Only text entries are readable by the model."""

    skill: Skill
    files: tuple[tuple[str, str | bytes], ...] = field(repr=False)
    index: bool = False
    revision: str = field(init=False)

    def __post_init__(self) -> None:
        files = tuple((path, data) for path, data in self.files)
        if len(files) > 64 or len(dict(files)) != len(files):
            raise ValueError("Use up to 64 distinct package entries.")
        identity = []
        size = 0
        for path, data in files:
            if len(path) > 150 or not all(
                re.fullmatch(r"[\w-][\w.-]*", part) for part in path.split("/")
            ):
                raise ValueError("Use relative package paths.")
            raw = data.encode() if isinstance(data, str) else data
            size += len(raw)
            if size > 256 * 1024:
                raise ValueError("Package attachments exceed 256 KiB.")
            identity.append((path, isinstance(data, str), hashlib.sha256(raw).hexdigest()))
        s = self.skill
        key = json.dumps([s.source, s.name, s.description, s.markdown, identity, self.index])
        revision = hashlib.sha256(key.encode()).hexdigest()[:24]
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "files", files)

    @property
    def document(self) -> Skill:
        if not self.files:
            return self.skill
        note = f"Relative paths use package revision {self.revision}. Read only required files."
        if self.index:
            note += " For a file index, read path . starting at offset 0."
        return replace(self.skill, markdown=f"{self.skill.markdown}\n\n{note}")

    def read(self, path: str, offset: int) -> str:
        """Page a snapshot by Unicode character offset, or by file number for the index."""
        if path == "." and self.index:
            names = sorted(dict(self.files))
            stop = min(offset + 5, len(names))
            text = "\n".join(names[offset:stop])
            total = len(names)
        else:
            data = dict(self.files).get(path)
            if data is None:
                return "Unknown path. Check the selected document."
            if isinstance(data, bytes):
                return "Application-only attachment. No model access."
            total = len(data)
            stop = min(offset + PAGE, total)
            text = data[offset:stop]
        if not 0 <= offset < max(1, total):
            return "Invalid offset."
        return json.dumps(
            {
                "revision": self.revision,
                "path": path,
                "start": offset,
                "end": stop,
                "next_offset": stop if stop < total else None,
                "text": text,
            },
            ensure_ascii=False,
        )


def resource_tools(*packages: Package) -> list[FunctionTool]:
    """Register a reader only for an agent with resource-bearing documents."""
    registered = {p.revision: p for p in packages if p.files}
    if not registered:
        return []

    @tool
    def read_skill_resource(
        ctx: ToolContext[Any], revision: str, path: str, offset: int = 0
    ) -> str:
        """Read a relative text file from the revision returned by read_skill. Start at zero and continue with next_offset until null. Reading never executes a script."""
        package = registered.get(revision)
        if (
            not package
            or not isinstance(ctx.agent, Agent)
            or package.document not in ctx.agent.skills
        ):
            return "Unavailable revision. Select an active skill again."
        return package.read(path, offset)

    return [read_skill_resource]


async def render(layout: str, count: int) -> str:
    """Run only our fixed, read-only SQL statement in a fresh in-memory database."""
    with closing(sqlite3.connect(":memory:")) as db:
        return str(db.execute(QUERY, {"layout": layout, "count": count}).fetchone()[0])


@dataclass
class BadgeJob:
    """One application-owned operation. Keep it for the lifetime of the approval and result."""

    allowed: bool = False
    events: list[str] = field(default_factory=list)
    artifact: bytes | None = field(default=None, repr=False)

    def bind(self, package: Package, count: int) -> FunctionTool:
        files = dict(package.files)
        layout = files.get(LAYOUT)
        if files.get(SCRIPT) != QUERY or not isinstance(layout, str) or len(layout) > 256:
            raise ValueError("The approved query and a short text template are required.")
        if not 1 <= count <= 99 or layout.count("{count}") != 1:
            raise ValueError("Check the batch size and template.")
        # A changed file or requested batch gets a different approval target.
        target = hashlib.sha256(f"{package.revision}:{count}".encode()).hexdigest()[:24]
        name = f"render_badge_{target}"

        @tool(name_override=name, needs_approval=True)
        async def run(ctx: ToolContext[Any], quantity: int) -> str:
            """Render the requested quantity of badges with the registered package template."""
            if (
                not self.allowed
                or quantity != count
                or not isinstance(ctx.agent, Agent)
                or package.document not in ctx.agent.skills
            ):
                return "Unavailable."
            return await self.execute(layout, count)

        return run

    async def execute(self, layout: str, count: int) -> str:
        if not self.allowed or self.events:
            return "Unavailable."
        self.events.append("started")
        try:
            output = await asyncio.wait_for(render(layout, count), timeout=2)
            if output != layout.replace("{count}", str(count)):
                raise ValueError("Unexpected artifact.")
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
    package = Package(
        Skill(
            "badges",
            description="Check batch rules and prepare event badges.",
            markdown="Check references/limits.txt first. For an allowed batch, use the registered renderer.",
        ),
        (
            ("references/limits.txt", "Allow up to ten badges."),
            (LAYOUT, "Admit {count}"),
            (SCRIPT, QUERY),
        ),
    )
    job = BadgeJob(allowed=True)
    renderer = job.bind(package, 3)
    agent = Agent(
        name="Events",
        skills=[package.document],
        tools=[*resource_tools(package), renderer],
    )
    config = RunConfig(tracing_disabled=True)
    print("The agent can read the badge template. Rendering three badges needs approval.")
    result = await Runner.run(agent, "Create a batch of three event badges.", run_config=config)
    if result.interruptions:
        state = result.to_state()
        for request in state.get_interruptions():
            if request.tool_name == renderer.name:
                print("The simulated reviewer approved the local badge renderer.")
                state.approve(request)
            else:
                state.reject(request)
        result = await Runner.run(agent, state, run_config=config)
    report_skill_read(result, package.document)
    # The demo's short batch rules fit on one page. Check that the model requested them.
    rules = package.read("references/limits.txt", 0)
    if any(
        isinstance(item, ToolCallOutputItem) and item.output == rules for item in result.new_items
    ):
        print("The reader returned the batch limit before the run finished.")
    else:
        print(
            "The reader did not return the batch limit. The app only authorized a batch of three."
        )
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
