"""Exercise the optional task adapters without starting a shell or loading third-party code."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agents import Skill
from agents.testing import ScriptedModel, assistant_message, function_call
from integration_tests.skill_tasks import Catalog, run_skill_use, run_skillsbench, skill_use_trace

GUIDE = Skill("guide", description="Review orders", markdown="Check the invoice before dispatch.")


async def execute(command: str) -> str:
    assert command == "inspect"
    return "invoice OK"


@pytest.mark.parametrize("catalog", [None, "full", "compact"])
async def test_task_metadata_and_control(catalog: Catalog | None) -> None:
    model = ScriptedModel(
        [
            [function_call("bash", {"command": "inspect"}, call_id="check")],
            [assistant_message("OK")],
        ]
    )
    trial = await run_skillsbench(
        "---\nlabel: hidden\n---\nReview this order",
        model=model,
        catalog=catalog,
        skills=[GUIDE],
        execute=execute,
    )
    first = model.calls[0]
    assert "hidden" not in str(first.input)
    assert "Review this order" in str(first.input)
    assert GUIDE.markdown not in str(first.system_instructions)
    assert ("guide" in str(first.system_instructions)) == (catalog is not None)
    assert ("read_skill" in {t.name for t in first.tools}) == (catalog is not None)
    assert trial.steps[0].result == "invoice OK"
    assert trial.steps[0].delivered
    assert trial.answer == "OK"


async def test_ordered_reads_and_trace_results() -> None:
    model = ScriptedModel(
        [
            [function_call("list_skills", {}, call_id="list")],
            [function_call("read_skill", {"skill_name": "wrong"}, call_id="wrong")],
            [function_call("read_skill", {"skill_name": "guide"}, call_id="read")],
            [function_call("bash", {"command": "inspect"}, call_id="check")],
            [assistant_message("OK")],
        ]
    )
    run = await run_skill_use(
        "Review", skill=GUIDE, model=model, catalog="compact", execute=execute
    )
    assert [step.delivered for step in run.steps] == [True, False, True, True]
    assert GUIDE.markdown in str(model.calls[3].input)
    events = list(skill_use_trace(run, model="offline"))
    inputs = [
        json.loads(e["event"]["delta"]["partial_json"])
        for e in events
        if "delta" in e.get("event", {})
    ]
    assert inputs == [{}, {"skill": "wrong"}, {"skill": "guide"}, {"command": "inspect"}]
    outputs = [e["message"]["content"][0] for e in events if e["type"] == "user"]
    assert [(o["tool_use_id"], o["content"]) for o in outputs[2:]] == [
        ("read", GUIDE.markdown),
        ("check", "invoice OK"),
    ]
    assert events[-1]["result"] == "OK"
    incomplete = replace(run, steps=[replace(run.steps[0], result=None)])
    with pytest.raises(ValueError, match="missing"):
        list(skill_use_trace(incomplete, model="offline"))
