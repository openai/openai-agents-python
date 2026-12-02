import asyncio

import pytest

from openai_agents import classic
from openai_agents.classic.testing import ScriptedModel, assistant_message


def test_voice_uses_classic_streaming_and_tracing():
    pytest.importorskip("numpy")
    from openai_agents.classic.voice import SingleAgentVoiceWorkflow

    model = ScriptedModel([[assistant_message("Hello.")]])
    workflow = SingleAgentVoiceWorkflow(classic.Agent(name="Speaker", model=model))

    async def speak():
        with classic.trace("Voice test", disabled=True):
            return [chunk async for chunk in workflow.run("Hi")]

    assert "".join(asyncio.run(speak())) == "Hello."
    model.assert_complete()
