"""Run against installed wheels from a clean directory."""

import asyncio
import unittest
from importlib.metadata import distribution
from pathlib import Path

import handoff_limit
from handoff_limit import limit_handoffs

from agents import Agent, RunConfig, Runner
from agents.plugins import PluginError
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


def route():
    first = ScriptedModel([[function_call("transfer_to_review", {}, call_id="transfer-1")]])
    middle = ScriptedModel([[function_call("transfer_to_editor", {}, call_id="transfer-2")]])
    last = ScriptedModel([[assistant_message("delivered")]])
    editor = Agent(name="editor", model=last)
    review = Agent(name="review", model=middle, handoffs=[editor])
    return Agent(name="desk", model=first, handoffs=[review]), last


class InstalledPluginTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Avoid creating the default remote exporter in this offline test process.
        set_trace_provider(DefaultTraceProvider())

    def test_metadata_without_loading_a_directory_of_plugins(self):
        package = distribution("example-agents-handoff-limit")
        (entry,) = package.entry_points.select(group="agents.plugins", name="handoff-limit")
        self.assertEqual(entry.value, "handoff_limit:limit_handoffs")
        self.assertEqual(package.version, limit_handoffs(1).version)
        self.assertEqual(
            Path(handoff_limit.__file__).resolve(),
            Path(package.locate_file("handoff_limit/__init__.py")).resolve(),
        )

    async def test_one_reused_plugin_counts_each_run_separately(self):
        config = RunConfig(plugins=[limit_handoffs(1)], tracing_disabled=True)

        async def run_once(streaming):
            desk, last = route()
            with self.assertRaisesRegex(PluginError, "turn 2"):
                if streaming:
                    stream = Runner.run_streamed(desk, "route", run_config=config)
                    async for _ in stream.stream_text():
                        pass
                else:
                    await Runner.run(desk, "route", run_config=config)
            self.assertFalse(last.calls)

        await asyncio.gather(run_once(False), run_once(True))
        await run_once(False)

    async def test_removal_and_explicit_allow(self):
        for plugins in [[], [limit_handoffs(2)]]:
            desk, last = route()
            result = await Runner.run(
                desk,
                "route",
                run_config=RunConfig(plugins=plugins, tracing_disabled=True),
            )
            self.assertEqual(result.final_output, "delivered")
            last.assert_complete()


if __name__ == "__main__":
    unittest.main()
