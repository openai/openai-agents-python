"""Use a live model with three capability selections and an in-memory sandbox."""

import asyncio
from pathlib import Path

from agents import ModelSettings, RunConfig, Runner
from agents.components import Skill
from agents.experimental.components import ToolAudit
from agents.sandbox import SandboxAgent
from agents.sandbox.capabilities import Shell
from agents.testing import scripted_sandbox_session
from examples.components import live_model


async def main() -> None:
    desk = SandboxAgent(
        name="Default",
        model=live_model(),
        model_settings=ModelSettings(store=False),
        instructions="Handle returns using the supplied policy. No workspace access is needed.",
        skills=[Skill.from_directory(Path(__file__).parent / "returns/skills/policy")],
        experimental={"components": [ToolAudit(emit=print)]},
    )
    for agent in (
        desk,
        desk.clone(name="Shell only", capabilities=[Shell()]),
        desk.clone(name="Empty", capabilities=[]),
    ):
        print(agent.name, [cap.type for cap in agent.capabilities])
        # Only the sandbox is simulated. Each agent sends real model requests.
        config = RunConfig(sandbox={"session": scripted_sandbox_session()}, tracing_disabled=True)
        result = await Runner.run(agent, "Can I return my order?", run_config=config)
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
