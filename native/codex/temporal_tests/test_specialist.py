"""Exercise exact SDK specialist bindings with the Temporal 1.28 plugin.

The local worker and scripted Responses server preserve the activity and replay
boundaries that an in-process model double cannot test.
"""

import asyncio
import shutil
from datetime import timedelta

from openai_agents.experimental.temporal import OpenAIAgentsPlugin

# Import the adapter before Temporal's Classic integration.
# isort: split
import pytest
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.contrib.openai_agents.workflow import activity_as_tool
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from openai_agents import Agent
from openai_agents.codex import RunError
from openai_agents.codex.testing import mock_responses

_specialist_effects: list[str] = []


@activity.defn(name="specialist.lookup")
async def specialist_lookup(key: str) -> str:
    """Return one synthetic specialist record."""
    _specialist_effects.append(key)
    if key == "fail":
        raise ApplicationError("Synthetic specialist lookup failure", non_retryable=True)
    return f"Evidence for {key}."


@workflow.defn
class SpecialistWorkflow:
    @workflow.run
    async def run(self, case: str) -> str:
        lookup = activity_as_tool(
            specialist_lookup,
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        child = Agent(model="fixture", tools=[lookup])
        if case == "invalid":
            child.subagents = True
        manager = Agent(
            model="fixture",
            tools=[child.as_tool("research", "Find evidence.", max_turns=4)],
        )
        try:
            result = await manager.run("Research a record.", max_turns=8)
        except RunError as error:
            return error.code
        except Exception as error:
            # Activity failures must reach workflow code without another model call.
            return type(error).__name__
        return result.output_text or "missing parent output"


@pytest.mark.parametrize("case", ["success", "invalid", "empty", "activity"])
def test_temporal_specialist_activity_boundaries_and_replay(case, tmp_path):
    cli = shutil.which("temporal")
    if cli is None:
        pytest.skip("Temporal CLI is required for the isolated adapter suite")
    _specialist_effects.clear()

    async def run():
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli) as env:
            with mock_responses(tmp_path) as model:
                if case != "invalid":
                    model.call("research", {"input": "Find the record."})
                    if case == "empty":
                        model.reply("")
                    else:
                        model.call(
                            "specialist_lookup", {"key": "fail" if case == "activity" else "record"}
                        )
                    if case == "success":
                        model.reply("Verified specialist answer.")
                        model.reply("Manager received the answer.")
                async with Worker(
                    env.client,
                    task_queue=f"specialist-{case}",
                    workflows=[SpecialistWorkflow],
                    activities=[specialist_lookup],
                    plugins=[OpenAIAgentsPlugin()],
                ):
                    handle = await env.client.start_workflow(
                        SpecialistWorkflow.run,
                        case,
                        id=f"specialist-{case}",
                        task_queue=f"specialist-{case}",
                        execution_timeout=timedelta(seconds=60),
                    )
                    answer = await handle.result()
                    history = await handle.fetch_history()
                expected = {
                    "success": "Manager received the answer.",
                    "invalid": "invalid_step",
                    "empty": "ActivityError",
                    "activity": "ActivityError",
                }
                assert answer == expected[case]
                requests = len(model.requests)
                assert requests == {"success": 4, "invalid": 0, "empty": 2, "activity": 2}[case]
                if case == "success":
                    (tmp_path / "A-specialist.json").write_text(history.to_json())
                    assert "Verified specialist answer." in str(model.requests[-1]["input"])
        scheduled = [
            event.activity_task_scheduled_event_attributes.activity_type.name
            for event in history.events
            if event.HasField("activity_task_scheduled_event_attributes")
        ]
        expected_activities = {
            "success": [
                "codex_model",
                "codex_model",
                "specialist.lookup",
                "codex_model",
                "codex_model",
            ],
            "invalid": [],
            "empty": ["codex_model", "codex_model"],
            "activity": ["codex_model", "codex_model", "specialist.lookup"],
        }
        assert scheduled == expected_activities[case]
        assert _specialist_effects == (
            [] if case in ("invalid", "empty") else ["fail" if case == "activity" else "record"]
        )
        await Replayer(
            workflows=[SpecialistWorkflow], plugins=[OpenAIAgentsPlugin()]
        ).replay_workflow(history)
        assert len(model.requests) == requests
        assert len(_specialist_effects) == (1 if case in ("success", "activity") else 0)

    asyncio.run(run())
