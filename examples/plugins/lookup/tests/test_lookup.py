"""Test the lookup package with only the SDK and a synthetic backend."""

from unittest import IsolatedAsyncioTestCase

from example_lookup import record_lookup

from agents import Agent, RunConfig, Runner
from agents.testing import ScriptedModel, function_call


class LookupTests(IsolatedAsyncioTestCase):
    async def test_backend_receives_only_the_approved_read(self) -> None:
        calls: list[tuple[str, str]] = []

        async def backend(user: str, key: str) -> str:
            calls.append((user, key))
            return "receipt"

        model = ScriptedModel([[function_call("lookup", {"key": "A"}, call_id="read")]])
        agent = Agent(
            name="Catalog",
            model=model,
            plugins=[record_lookup(backend)],
            tool_use_behavior="stop_on_first_tool",
        )
        config = RunConfig(tracing_disabled=True)
        pending = await Runner.run(agent, "lookup", context="north", run_config=config)
        self.assertEqual(calls, [])
        state = pending.to_state()
        state.approve(pending.interruptions[0])
        result = await Runner.run(agent, state, context="north", run_config=config)
        self.assertEqual(result.final_output, "receipt")
        self.assertEqual(calls, [("north", "A")])
