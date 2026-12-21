"""Run against an installed demo-turn wheel and the candidate SDK."""

import unittest
from importlib.metadata import version

from demo_turn import instruct_on

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


async def turn_probe():
    set_trace_provider(DefaultTraceProvider())

    @tool
    async def ping() -> str:
        """Return a fixed value."""
        return "ok"

    model = ScriptedModel([[function_call("ping", {}, call_id="p")], [assistant_message("done")]])
    await Runner.run(
        Agent(name="Demo", model=model, tools=[ping]),
        "ping",
        run_config=RunConfig(plugins=[instruct_on(2, "Second")]),
    )
    model.assert_complete()
    observed = [call.system_instructions for call in model.calls]
    print("demo-turn", version("demo-turn"), observed)
    return observed


class TurnTest(unittest.IsolatedAsyncioTestCase):
    async def test_turn_two(self):
        self.assertEqual(await turn_probe(), [None, "Second"])
