"""Test the installed package at the model boundary without an API key."""

from __future__ import annotations

import unittest
from importlib.metadata import entry_points, version

from example_turn_note import turn_note

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call


@tool
async def price() -> str:
    return "12 credits"


class TurnNoteTests(unittest.IsolatedAsyncioTestCase):
    def test_installed_factory(self) -> None:
        (entry,) = entry_points(group="openai_agents.plugins.v1", name="example.turn-note")
        self.assertIs(entry.load(), turn_note)
        plugin = turn_note(1, "Use metric units.")
        self.assertEqual(plugin.name, entry.name)
        self.assertEqual(plugin.version, version("agents-example-turn-note"))

    def test_rejects_turn_zero(self) -> None:
        with self.assertRaises(ValueError):
            turn_note(0, "Use metric units.")

    async def test_only_the_requested_turn_gets_the_note(self) -> None:
        for streamed in (False, True):
            with self.subTest(streamed=streamed):
                model = ScriptedModel(
                    [
                        [function_call("price", {}, call_id="first")],
                        [function_call("price", {}, call_id="second")],
                        [assistant_message("12 credits")],
                    ]
                )
                agent = Agent(
                    name="shop",
                    instructions="Quote prices.",
                    tools=[price],
                    model=model,
                    plugins=[turn_note(2, "Check unit prices.")],
                )
                config = RunConfig(tracing_disabled=True)
                if streamed:
                    result = Runner.run_streamed(agent, "Check twice.", run_config=config)
                    async for _ in result.stream_events():
                        pass
                else:
                    await Runner.run(agent, "Check twice.", run_config=config)
                first, second, third = (call.system_instructions for call in model.calls)
                self.assertEqual(first, "Quote prices.")
                self.assertEqual(second, "Quote prices.\nCheck unit prices.")
                self.assertEqual(third, first, "The note repeated on turn three.")
                self.assertEqual(agent.instructions, "Quote prices.")
