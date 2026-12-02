import asyncio
import os

import pytest

from openai_agents.codex import Agent, function_tool
from openai_agents.codex.testing import mock_responses


def test_installed_fixture_runs_tool_and_restores_environment(tmp_path):
    before = dict(os.environ)
    with mock_responses(tmp_path) as model:
        seen = []

        @function_tool
        def lookup(value: int) -> str:
            seen.append(value)
            return f"result-{value}"

        model.call("lookup", {"value": 17})
        model.reply("Done.")
        result = asyncio.run(Agent(model="test", tools=[lookup]).run("Look up.", environment=None))
        assert result.output_text == "Done."
        assert seen == [17]
        assert "result-17" in str(model.requests[-1]["input"])
        assert os.environ["OPENAI_API_KEY"] == "mock-api-key"
    assert dict(os.environ) == before


def test_fixture_restores_environment_after_failure(tmp_path):
    before = dict(os.environ)
    with pytest.raises(RuntimeError, match="application failed"):
        with mock_responses(tmp_path) as model:
            model.reply("Unused.")
            raise RuntimeError("application failed")
    assert dict(os.environ) == before
