"""Regression: a request for turn two must not affect the first request."""

import asyncio
import sys
from importlib.metadata import version

from northstar_turn import turn_instruction

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


@tool
def ping() -> str:
    return "pong"


async def check() -> None:
    model = ScriptedModel([[function_call("ping", {}, call_id="one")], [assistant_message("done")]])
    agent = Agent(name="Test", instructions="Base", tools=[ping], model=model)
    plugin = turn_instruction("Second", turn=2)
    await Runner.run(agent, "go", run_config=RunConfig(plugins=[plugin], tracing_disabled=True))
    model.assert_complete()
    observed = [call.system_instructions for call in model.calls]
    release = version("northstar-turn")
    print(f"northstar-turn {release}:", observed)
    if "--reproduce" in sys.argv:
        assert release == "1.0.0"
        assert observed == ["Base\nSecond", "Base"]
    else:
        assert observed == ["Base", "Base\nSecond"]


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(check())
