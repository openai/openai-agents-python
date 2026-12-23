"""Check eligibility and quote postage once the customer provides the parcel weight."""

import asyncio
from pathlib import Path

from agents import Agent, Runner, ToolCallOutputItem
from agents.components import Plugin, Skill
from agents.experimental.components import Skills


async def main() -> None:
    root = Path(__file__).parents[1]
    returns = Plugin.from_directory(root / "returns", allow_scripts=False)
    # Only the reviewed postage package may run its calculator on the host.
    postage = Skill.from_directory(root / "postage", allow_scripts=True)
    agent = Agent(
        name="Return quotes",
        instructions=(
            "Explain return eligibility and quote standard shipping separately. "
            "Ask for missing details. Only quote a price returned by the calculator. "
            "Do not issue a refund or buy a shipping label."
        ),
        plugins=[returns],
        skills=[postage],
        # Every request needs the store policy. The model can look up postage on demand.
        experimental={"components": [Skills(selected_skills=["returns:policy"])]},
    )

    question = (
        "Can I return an unworn jacket delivered 10 days ago? "
        "How much would standard shipping back to the store cost?"
    )
    print("The app includes the returns policy in both requests.")
    print(f"Customer - {question}")
    first = await Runner.run(agent, question)
    print(f"Support - {first.final_output}")

    # Keep the conversation, including any procedure the model already read.
    follow_up = "The packed jacket weighs 1.2 kg."
    history = first.to_input_list()
    history.append({"role": "user", "content": follow_up})
    print(f"Customer - {follow_up}")
    second = await Runner.run(agent, history)
    for item in second.new_items:
        if isinstance(item, ToolCallOutputItem) and isinstance(item.output, str):
            if item.output.startswith("Shipping quote -"):
                print(f"Calculator - {item.output}")
                break
    else:
        print("No calculator quote was returned. Check the rate before sending the reply.")
    print(f"Draft reply - {second.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
