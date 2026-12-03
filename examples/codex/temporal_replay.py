"""Record individual activities on a local Temporal server, then replay offline."""

import asyncio
import json
import shutil
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from openai_agents.experimental.temporal import OpenAIAgentsPlugin

# Import the adapter before any workflow that imports Temporal's Agents integration.
# isort: split
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.contrib.openai_agents.workflow import activity_as_tool
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from openai_agents import Agent
from openai_agents.codex.testing import mock_responses

lookups: list[str] = []


@activity.defn(name="catalog.lookup")
async def lookup(key: str) -> str:
    """Look up the label for a key."""
    lookups.append(key)
    return key.upper()


@workflow.defn
class Catalog:
    @workflow.run
    async def run(self, model: str) -> str | None:
        tool = activity_as_tool(
            lookup,
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
        result = await Agent(model=model, tools=[tool]).run("Find the labels.")
        return result.output_text


async def main() -> None:
    cli = shutil.which("temporal")
    if cli is None:
        raise RuntimeError("Install the Temporal CLI and add it to PATH.")

    async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli) as env:
        with TemporaryDirectory() as tmp, mock_responses(Path(tmp)) as model:
            model.call("lookup", {"key": "a"}, call_id="a")
            model.respond(
                *(
                    {
                        "type": "function_call",
                        "name": "lookup",
                        "call_id": key,
                        "arguments": json.dumps({"key": key}),
                    }
                    for key in ("b", "c")
                )
            )
            model.reply("A, B, C")
            async with Worker(
                env.client,
                task_queue="catalog",
                workflows=[Catalog],
                activities=[lookup],
                plugins=[OpenAIAgentsPlugin()],
            ):
                handle = await env.client.start_workflow(
                    Catalog.run,
                    "fixture",
                    id="catalog",
                    task_queue="catalog",
                    execution_timeout=timedelta(seconds=60),
                )
                result = await handle.result()
                assert result == "A, B, C"
                history = await handle.fetch_history()
            assert len(model.requests) == 3 and sorted(lookups) == ["a", "b", "c"]

    scheduled = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]
    assert [event.activity_type.name for event in scheduled] == [
        "codex_model",
        "catalog.lookup",
        "codex_model",
        "catalog.lookup",
        "catalog.lookup",
        "codex_model",
    ]
    assert [event.retry_policy.maximum_attempts for event in scheduled] == [1, 2, 1, 2, 2, 1]
    assert scheduled[3].start_to_close_timeout.seconds == 10

    # Both servers and the worker have stopped. Replay uses only the recorded history.
    await Replayer(workflows=[Catalog], plugins=[OpenAIAgentsPlugin()]).replay_workflow(history)
    assert len(model.requests) == len(lookups) == 3
    print("Replayed three model calls and three tool calls without repeating any.")


if __name__ == "__main__":
    asyncio.run(main())
