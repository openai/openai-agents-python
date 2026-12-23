"""Compare a model-selected skill with one selected by the app."""

import asyncio
from typing import Any

from agents import Agent, RunConfig, Runner, Skill, trace
from agents.components import Skills, ToolAudit, ToolEvent
from agents.run_config import CallModelData, ModelInputData
from examples.components import ASSETS


async def main() -> None:
    policy = Skill.from_directory(ASSETS / "plugins/returns/skills/policy")
    events: list[ToolEvent] = []
    # The default loader comes with skills=. We add ToolAudit only to show what the model calls.
    audit = ToolAudit(emit=events.append)
    automatic = Agent(name="Returns", skills=[policy], experimental={"components": [audit]})
    # Select by source:name to include the policy in the first request without a reader call.
    # Replacing the component list also replaces the observer, so include it again.
    selected = automatic.clone(
        experimental={"components": [Skills(selected_skills=["standalone:policy"]), audit]}
    )

    # ToolAudit sees reader calls. Inspect the requests to see if the model received the text.
    requests: list[str | None] = []

    def inspect_request(data: CallModelData[Any]) -> ModelInputData:
        request = data.model_data
        if policy.markdown in (request.instructions or ""):
            requests.append("full policy in the app's instructions")
        elif any(
            isinstance(item, dict)
            and item.get("type") == "function_call_output"
            and item.get("output") == policy.markdown
            for item in request.input
        ):
            requests.append("full policy from read_skill")
        else:
            requests.append(None)
        return request

    question = "Can I return this jacket?"
    print(f'Customer asks "{question}"')
    print(f'Available skill - "{policy.name}"\nWhen to use it - {policy.description}')
    with trace("Compare automatic and app-selected skills"):
        for agent, heading in (
            (automatic, "1. The model decides whether to read the policy"),
            (selected, "2. The app selects the policy before the run"),
        ):
            print(f"\n{heading}")
            events.clear()
            requests.clear()
            result = await Runner.run(
                agent,
                question,
                run_config=RunConfig(call_model_input_filter=inspect_request),
            )
            reads = sum(e.phase == "start" and e.tool_name == "read_skill" for e in events)
            print(f"  ToolAudit - read_skill calls observed: {reads}")
            for number, detail in enumerate(requests, start=1):
                print(f"  Request {number} - {detail or 'name and description only'}")
            if requests[0]:
                print("  Skill LOADED by the app - no reader call needed.")
            elif any(requests):
                print("  Skill LOADED on demand - the model received the policy from read_skill.")
            else:
                print("  Skill NOT LOADED - the model answered without the policy text.")
            print(f"  Model answer - {result.final_output}")

    print("\nCheck whether each answer follows the policy in SKILL.md")
    print(policy.markdown.strip())


if __name__ == "__main__":
    asyncio.run(main())
