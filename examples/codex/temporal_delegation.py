"""Run a catalog-backed specialist on a local Temporal worker with a scripted model."""

import asyncio
import shutil
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from openai_agents.experimental.temporal import (
    OpenAIAgentsPlugin,
    TemporalToolCatalog,
    run_with_subagents,
)

# Import the adapter before Temporal's Agents integration.
# isort: split
from temporalio import activity, workflow
from temporalio.contrib.openai_agents.workflow import activity_as_tool
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from openai_agents import Agent
from openai_agents.codex.testing import mock_responses


@activity.defn(name="inventory.stock")
async def stock(sku: str) -> str:
    """Count available widgets for a SKU."""
    return f"{sku}: 5 in stock"


def inventory() -> TemporalToolCatalog:
    lookup = activity_as_tool(stock, start_to_close_timeout=timedelta(seconds=10))
    return TemporalToolCatalog(revision="inventory-v1", views={"store": [lookup]})


@workflow.defn
class Inventory:
    @workflow.run
    async def run(self, model: str) -> str | None:
        shared = inventory().tools(view="store")
        specialist = Agent(model=model, instructions="Check inventory.", tools=shared)
        research = specialist.as_tool("research", "Check an item's stock.", max_turns=4)
        manager = Agent(model=model, tools=[*shared, research])
        # The manager may also start a generic child and collect its answer later.
        result = await run_with_subagents(
            manager,
            "Check the stock of A12.",
            child_tools=shared,
            max_active=2,
            max_children=4,
            child_max_turns=6,
            max_turns=12,
        )
        return result.output_text


async def main() -> None:
    cli = shutil.which("temporal")
    if cli is None:
        raise RuntimeError("Install the Temporal CLI and add it to PATH.")

    async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli) as env:
        with TemporaryDirectory() as tmp, mock_responses(Path(tmp)) as model:
            model.call("research", {"input": "Find A12."})
            model.call(
                "browse_catalog",
                {
                    "source": (
                        "const matches = ALL_TOOLS.filter(t => t.description.includes('widgets')); "
                        "text(matches.map(t => t.name))"
                    )
                },
            )
            model.call("invoke_tool", {"name": "stock", "arguments_json": '{"sku":"A12"}'})
            model.reply("A12 has five units.")
            model.reply("Five units available.")
            async with Worker(
                env.client,
                task_queue="inventory-v1",
                workflows=[Inventory],
                activities=[stock, inventory().browse],
                plugins=[OpenAIAgentsPlugin()],
            ):
                handle = await env.client.start_workflow(
                    Inventory.run,
                    "fixture",
                    id="inventory",
                    task_queue="inventory-v1",
                    execution_timeout=timedelta(seconds=60),
                )
                result = await handle.result()
                history = await handle.fetch_history()
                assert "A12: 5 in stock" in str(model.requests[3]["input"])
                assert "A12 has five units." in str(model.requests[4]["input"])

    await Replayer(workflows=[Inventory], plugins=[OpenAIAgentsPlugin()]).replay_workflow(history)
    print(result)


if __name__ == "__main__":
    asyncio.run(main())
