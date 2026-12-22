"""Show when a live model receives a procedure."""

import asyncio
from pathlib import Path
from typing import Any

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.components import Skill
from agents.run_config import CallModelData, ModelInputData
from examples.components import live_model


async def main() -> None:
    policy = Skill.from_directory(Path(__file__).parent / "returns/skills/policy")
    agent = Agent(
        name="Returns",
        skills=[policy],
        model=live_model(),
        model_settings=ModelSettings(store=False),
    )

    def inspect_request(data: CallModelData[Any]) -> ModelInputData:
        request = data.model_data
        delivered = any(
            isinstance(item, dict)
            and item.get("type") == "function_call_output"
            and item.get("output") == policy.markdown
            for item in request.input
        )
        print("Policy document in model input:", delivered)
        return request

    result = await Runner.run(
        agent,
        "Can I return this jacket?",
        run_config=RunConfig(tracing_disabled=True, call_model_input_filter=inspect_request),
    )
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
