"""Run the skill and plugin workflows offline using their checked-in packages."""

import asyncio
import json
from functools import partial

import pytest

from agents import Agent, RunConfig, Runner
from agents.plugins import Plugin
from agents.skills import Skill
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import AgentSpanData
from examples.plugins import ASSETS
from examples.plugins.workflows import (
    return_quote,
    session_planner,
    venue_handoff,
)
from examples.skills import ASSETS as SKILLS
from examples.skills.workflows import incident_updates
from tests.testing_processor import fetch_ordered_spans, fetch_traces


@pytest.mark.asyncio
async def test_only_the_venue_agent_can_read_directions() -> None:
    conference = Plugin.from_directory(ASSETS / "conference")
    assert not conference.skipped
    model = ScriptedModel(
        [
            [function_call("transfer_to_venue", {}, call_id="transfer")],
            [function_call("read_skill", {"skill_name": "directions"}, call_id="route")],
            [assistant_message("Take exit 4.")],
        ]
    )
    result = await Runner.run(
        venue_handoff.welcome_desk(conference),
        "Which exit leads to Cedar Hall?",
        run_config=RunConfig(model=model),
    )
    assert result.last_agent.name == "Venue"
    welcome, venue, answer = model.calls
    assert not welcome.tools
    assert "read_skill" in {tool.name for tool in venue.tools}
    assert any(
        item.get("call_id") == "route" and "lift B" in item["output"]
        for item in answer.input
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    )


@pytest.mark.asyncio
async def test_each_draft_gets_only_its_own_instructions() -> None:
    procedures = Skill.from_directories(SKILLS / "incident")
    assert {skill.name for skill in procedures} == {"customer-update", "shift-brief"}
    for skill in procedures:
        model = ScriptedModel([[assistant_message("Draft")]])
        await Runner.run(
            incident_updates.draft_agent(skill),
            incident_updates.REPORT,
            run_config=RunConfig(model=model),
        )
        (call,) = model.calls
        assert not call.tools
        assert call.system_instructions
        assert [s.name for s in procedures if s.markdown in call.system_instructions] == [
            skill.name
        ]


def test_itinerary_is_checked_against_the_packaged_program() -> None:
    conference = Plugin.from_directory(ASSETS / "conference")
    sessions = next(skill for skill in conference.skills if skill.name == "sessions")
    program = json.loads(sessions.resource_bytes("references/program.json"))

    def check(design: str, testing: str) -> str:
        plan = session_planner.Itinerary(design_id=design, testing_id=testing)
        return session_planner.check_plan(plan, program)

    assert check("D1", "T2").splitlines() == [
        "09:00-10:00  Designing a search box",
        "10:15-11:00  Testing keyboard navigation",
    ]
    assert "overlap" in check("D1", "T1")
    assert "Needs review" in check("D1", "unknown")
    assert "Needs review" in check("T2", "D1")


def test_return_quote_after_a_postage_lookup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    subprocess_loop: asyncio.AbstractEventLoop,
) -> None:
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "postage"}, call_id="lookup")],
            [assistant_message("What is the parcel weight?")],
            [
                function_call(
                    "run_skill_script",
                    {"skill_name": "postage", "path": "scripts/quote.py", "args": ["1.2"]},
                    call_id="rate",
                )
            ],
            [assistant_message("Done.")],
        ]
    )
    # Keep the two real runs, history and local calculator while replacing only the default model.
    monkeypatch.setattr(return_quote, "Agent", partial(Agent, model=model))
    subprocess_loop.run_until_complete(return_quote.main())
    (trace,) = fetch_traces()
    assert trace.name == "Return shipping quote"
    spans = fetch_ordered_spans()
    assert sum(isinstance(span.span_data, AgentSpanData) for span in spans) == 2
    assert {span.trace_id for span in spans} == {trace.trace_id}

    follow_up = model.calls[2]
    assert "What is the parcel weight?" in str(follow_up.input)
    assert "1.2 kg" in str(follow_up.input)
    assert "An unworn item" in str(follow_up.system_instructions)
    assert "scripts/quote.py" in str(follow_up.system_instructions)
    # The base charge is $3.25 plus $1.15 for each whole or partial kilogram.
    quote = "Shipping quote - USD 5.55 for 2 billable kg"
    assert quote in str(model.calls[-1].input)
    assert f"Calculator - {quote}" in capsys.readouterr().out
