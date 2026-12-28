"""Use a live model with three capability selections and an in-memory sandbox."""

import asyncio

from agents import RunConfig, Runner, Skill, trace
from agents.sandbox import SandboxAgent
from agents.sandbox.capabilities import Shell
from agents.testing import scripted_sandbox_session
from examples.skills import ASSETS
from examples.skills._report import report_skill_read


async def main() -> None:
    policy = Skill.from_directory(ASSETS / "policy")
    # Workspace capabilities can change independently of the policy reader.
    desk = SandboxAgent(
        name="Default",
        instructions="Handle returns using the supplied policy. No workspace access is needed.",
        skills=[policy],
    )
    print("The same return policy is available with three simulated workspace configurations.")
    print('Customer asks "Can I return my order?"')
    with trace("Compare sandbox capabilities"):
        for agent in (
            desk,
            desk.clone(name="Shell only", capabilities=[Shell()]),
            desk.clone(name="Empty", capabilities=[]),
        ):
            capabilities = ", ".join(cap.type for cap in agent.capabilities) or "none"
            print(f"\n{agent.name} configuration - workspace capabilities: {capabilities}")
            # Only the sandbox is simulated. Each agent sends real model requests.
            config = RunConfig(sandbox={"session": scripted_sandbox_session()})
            result = await Runner.run(agent, "Can I return my order?", run_config=config)
            report_skill_read(result, policy)
            print(f"  Model answer - {result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
