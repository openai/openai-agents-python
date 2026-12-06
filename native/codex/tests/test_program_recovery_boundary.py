"""Check program recovery rejection before model generation or external effects.

These tests exercise the alpha Agent and its existing model-step adapters. They
prove the unsupported boundary, not durable execution of a hosted program.
"""

import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from openai_agents import Agent
from openai_agents.classic import FunctionTool as ClassicFunctionTool, ProgrammaticToolCallingTool
from openai_agents.codex import RunError
from openai_agents.experimental.model_steps import use_model_steps


class _BeforeGeneration(Exception):
    pass


class TestProgramRecoveryBoundary(unittest.TestCase):
    def _tool(self, effects, *, programmatic=False, protected=False):
        async def invoke(_context, _arguments):
            effects.append("write")
            return "created"

        return ClassicFunctionTool(
            name="save_forecast",
            description="Save the forecast.",
            params_json_schema={
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
                "additionalProperties": False,
            },
            on_invoke_tool=invoke,
            needs_approval=protected,
            allowed_callers=["programmatic"] if programmatic else None,
        )

    def test_plain_classic_function_reaches_the_alpha_generation_boundary(self):
        async def run():
            effects, requests = [], []

            async def execute(request):
                requests.append(request)
                raise _BeforeGeneration

            agent = Agent(model="fixture", tools=[self._tool(effects)])
            with use_model_steps(execute), self.assertRaises(_BeforeGeneration):
                await agent.run("Save the forecast.")
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["input"]["kind"], "start")
            self.assertEqual(effects, [])

        asyncio.run(run())

    def test_program_features_fail_before_alpha_generation_or_callback(self):
        async def run():
            for feature in ("caller", "host"):
                with self.subTest(feature=feature):
                    effects, requests = [], []

                    async def execute(request):
                        requests.append(request)
                        raise AssertionError("Unsupported configuration reached generation")

                    tools = [
                        self._tool(effects, programmatic=True),
                        ProgrammaticToolCallingTool(),
                    ]
                    if feature == "host":
                        tools.reverse()
                    agent = Agent(model="fixture", tools=tools)
                    with use_model_steps(execute), self.assertRaises(RunError) as caught:
                        await agent.run("Save the forecast.")
                    self.assertEqual(caught.exception.code, "invalid_step")
                    self.assertEqual(requests, [])
                    self.assertEqual(effects, [])

        asyncio.run(run())

    def test_durable_adapter_cannot_park_a_classic_program_approval(self):
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            self.skipTest("Requires the existing encrypt extra")
        from openai_agents.experimental import durable
        from openai_agents.experimental.durable import SQLiteModelSteps

        async def run():
            effects, requests, reviews = [], [], []

            async def review(request):
                reviews.append(request)
                return True

            async def execute(request, **_kwargs):
                requests.append(request)
                raise AssertionError("Unsupported configuration reached generation")

            agent = Agent(
                model="fixture",
                tools=[
                    self._tool(effects, programmatic=True, protected=True),
                    ProgrammaticToolCallingTool(),
                ],
                approval_handler=review,
            )
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "approvals.db"
                host = SQLiteModelSteps(
                    path,
                    encryption_key=Fernet.generate_key(),
                    approval_scope="fixture-account:policy-v1:tool-v1",
                )
                with patch.object(durable, "run_model_step", execute):
                    with self.assertRaises(RunError) as caught:
                        await agent.run(
                            "Save the forecast.", durable=host, operation_id="fixture-op"
                        )
                self.assertEqual(caught.exception.code, "unsupported_step")
                with closing(sqlite3.connect(path)) as db:
                    count = db.execute("SELECT count(*) FROM agents_model_steps").fetchone()[0]
                self.assertEqual(count, 0)
                self.assertEqual(requests, [])
                self.assertEqual(reviews, [])
                self.assertEqual(effects, [])

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
