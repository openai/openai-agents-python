"""Check eligibility and quote postage once the customer provides the parcel weight."""

import asyncio

from agents import Agent, Plugin, Runner, Skill, ToolCallOutputItem, trace
from agents.skills import SkillConfig
from examples.plugins import ASSETS
from examples.skills import ASSETS as SKILLS


async def main() -> None:
    returns = Plugin.from_directory(ASSETS / "returns", allow_scripts=False)
    # Only the reviewed postage package may run its calculator on the host.
    postage = Skill.from_directory(SKILLS / "postage", allow_scripts=True)
    agent = Agent(
        name="Return quotes",
        instructions=(
            "Explain return eligibility and quote standard shipping separately. "
            "Ask for the parcel weight if missing. Once you have it, run the postage calculator "
            "and quote only the price it returns. "
            "Do not issue a refund or buy a shipping label."
        ),
        plugins=[returns],
        skills=[postage],
        # Every request needs the store policy. The model can look up postage on demand.
        skill_config=SkillConfig(selected_skills=["returns:policy"]),
    )

    question = (
        "Can I return an unworn jacket delivered 10 days ago? "
        "How much would standard shipping back to the store cost?"
    )
    print("First request - The app selects the returns policy. The model can look up postage.")
    print(f"Customer - {question}")
    # One trace groups both runs without carrying skill selections across requests.
    with trace("Return shipping quote"):
        first = await Runner.run(agent, question)
        print(f"Support - {first.final_output}")

        follow_up = "The packed jacket weighs 1.2 kg."
        history = first.to_input_list()
        history.append({"role": "user", "content": follow_up})
        print(f"Customer - {follow_up}")
        # History preserves the conversation, but a previous read does not select a script for a new run.
        # Now that the customer has supplied the weight, the app selects both procedures for this quote.
        quote_agent = agent.clone(
            skill_config=SkillConfig(selected_skills=["returns:policy", "postage"])
        )
        print("Follow-up - The app selects the returns policy and postage calculator for this run.")
        second = await Runner.run(quote_agent, history)
    for item in second.new_items:
        if isinstance(item, ToolCallOutputItem) and isinstance(item.output, str):
            if item.output.startswith("Shipping quote -"):
                print(f"Calculator - {item.output.strip()}")
                break
    else:
        print("No calculator quote was returned. Check the rate before sending the reply.")
    print(f"Draft reply - {second.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
