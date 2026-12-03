import asyncio
import json
import subprocess
import sys
from importlib.metadata import distribution, version
from importlib.resources import files
from pathlib import Path

import pytest

import openai_agents
from openai_agents import Agent, Runner, classic, codex, realtime
from openai_agents.realtime.testing import ScriptedRealtimeModel


def test_sdk_entry_points(mock_model):
    assert Agent is codex.Agent
    assert Runner is codex.Runner
    assert not hasattr(openai_agents, "function_tool")
    assert openai_agents.__version__ == classic.__version__ == codex.__version__
    assert openai_agents.__version__ == version("openai-agents")
    assert codex.codex_version() == version("openai-codex-cli-bin")
    mock_model.reply("Ready.")
    result = asyncio.run(Runner.run(Agent(model="gpt-5.4"), input="Hello"))
    assert result.output_text == "Ready."
    with pytest.raises(TypeError, match="classic.Runner"):
        asyncio.run(Runner.run(classic.Agent(name="Helper"), "Hello"))


@pytest.mark.parametrize("first", ["classic", "realtime"])
def test_import_does_not_load_codex(first):
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            f"from openai_agents import {first}\n"
            "import sys\n"
            "assert 'openai_agents.codex' not in sys.modules\n"
            "assert 'openai_agents.codex._native' not in sys.modules\n"
            "from openai_agents import Agent, Runner, codex\n"
            "assert Agent is codex.Agent and Runner is codex.Runner\n",
        ],
        check=True,
    )


def test_installed_v0_api_inventory():
    root = Path(__file__).resolve().parents[3]
    contract = json.loads((root / "tests/fixtures/released_api_contract.json").read_text("utf-8"))
    assert set(contract["required_top_level_exports"]) <= set(classic.__all__)
    sdk = files("openai_agents")
    for module in contract["public_modules"]:
        prefix, *rest = module.split(".")
        assert prefix == "agents"
        if rest[:1] != ["realtime"]:
            rest.insert(0, "classic")
        path = "/".join(rest)
        assert sdk.joinpath(f"{path}.py").is_file() or sdk.joinpath(f"{path}/__init__.py").is_file()

    assert sdk.joinpath("py.typed").is_file()
    assert sdk.joinpath("classic/sandbox/memory/prompts/memory_read_prompt.md").is_file()
    assert not any(path.parts[0] == "agents" for path in distribution("openai-agents").files)


def test_realtime_uses_classic_tools():
    @classic.function_tool
    def echo(value: str) -> str:
        return value

    async def connect():
        model = ScriptedRealtimeModel()
        agent = realtime.RealtimeAgent(name="Helper", tools=[echo])
        async with await realtime.RealtimeRunner(agent, model=model).run():
            settings = model.connect_calls[0]["initial_model_settings"]
            assert settings["tools"][0] is echo
            assert isinstance(echo, classic.FunctionTool)
            assert not isinstance(echo, codex.FunctionTool)
        model.assert_complete()

    asyncio.run(connect())


def test_realtime_agent_start():
    async def connect():
        agent = realtime.RealtimeAgent[str](
            name="Helper", instructions=lambda ctx, agent: f"{agent.name} assists {ctx.context}."
        )
        model = ScriptedRealtimeModel()
        session = agent.start(
            model=model,
            config={"model_settings": {"voice": "coral"}},
            context="Kai",
            model_config={"call_id": "test-call"},
        )
        assert not model.connect_calls
        async with session:
            (call,) = model.connect_calls
            assert call["call_id"] == "test-call"
            settings = call["initial_model_settings"]
            assert settings["instructions"] == "Helper assists Kai."
            assert settings["voice"] == "coral"
        assert model.close_calls == 1

    asyncio.run(connect())
