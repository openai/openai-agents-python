"""Resume a real pre-relocation Classic snapshot without model service calls."""

import asyncio
import json
from pathlib import Path

from openai_agents.classic import RunConfig, Runner, RunState
from openai_agents.classic._run_state_agent_identity import _agent_identity_signature

from .classic_resume_support import DeterministicModel, approval_graph

FIXTURE = Path(__file__).parent / "fixtures" / "classic_pending_approval.json"


def test_pre_relocation_identity_and_pending_approval():
    historical = json.loads(FIXTURE.read_text())
    # Reverse graph order so ordinal fallback cannot silently choose the wrong worker.
    root, low, high = approval_graph()
    assert {
        name: _agent_identity_signature(agent)
        for name, agent in (("root", root), ("low", low), ("high", high))
    } == historical["agent_signatures"]

    async def resume():
        state = await RunState.from_json(root, historical["state"])
        pending = state.get_interruptions()
        assert len(pending) == 1
        assert pending[0].agent is high
        assert pending[0].agent is not low
        state.approve(pending[0])
        return await Runner.run(root, state, run_config=RunConfig(tracing_disabled=True))

    result = asyncio.run(resume())
    assert result.final_output == "resumed"
    assert result.last_agent is high
    assert result.context_wrapper.context["effects"] == ["before", "approved"]
    assert result.interruptions == []
    assert root.model.calls == ()
    assert low.model.calls == ()
    assert isinstance(high.model, DeterministicModel)
    high.model.assert_complete()
