"""Exercise P0 scoring without a provider, installed CLI or network."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agents.testing import ScriptedModel, assistant_message, function_call
from integration_tests import _skill_codex as cli
from integration_tests._skill_service import records
from integration_tests._skill_workflows import (
    PANELS,
    Workflow,
    catalog_for,
    evaluate_workflow,
    workflows,
)
from integration_tests.skill_benchmark import fixture


def task(kind: str) -> Workflow:
    return next(c for c in workflows("p0") if c.name == f"p0-ferry-{kind}-en")


def test_panels_are_distinct_and_actions_are_available() -> None:
    seen: set[str] = set()
    assert len({fixture(k) for k in [*PANELS, "all"]}) == 4
    for suite, count in zip(PANELS, (63, 180, 61), strict=True):
        cases = workflows(suite)
        assert len(cases) == len({c.name for c in cases}) == count
        for panel in PANELS[suite]:
            catalog = catalog_for(panel)
            assert len(catalog) == 18 and seen.isdisjoint(catalog)
            seen.update(catalog)
            routes = records(panel)
            assert len(routes) == 24
            for c in cases:
                if c.panel == panel:
                    for s in c.steps:
                        assert set(s.skills) <= catalog.keys()
                        for route, owner in s.actions:
                            assert route in routes
                            assert (
                                owner is None
                                or owner in s.skills
                                and route in catalog[owner].markdown
                            )


def read(kind: str):
    return function_call("read_skill", {"skill_name": "ferry-" + kind}, call_id=kind)


def lookup(route: str):
    return function_call("lookup", {"route": route}, call_id=route)


@pytest.mark.parametrize("order", ["correct", "parallel", "reversed", "omitted"])
async def test_two_skills_must_precede_their_own_lookups(order: str) -> None:
    calls = [[read("revision")], [lookup("J21")], [read("initial")], [lookup("B71")]]
    if order == "parallel":
        calls[2:] = [[read("initial"), lookup("B71")]]
    elif order == "reversed":
        calls.reverse()
    elif order == "omitted":
        del calls[2]
    model = ScriptedModel([*calls, [assistant_message("ferry_revised,ferry_filed")]])
    row = await evaluate_workflow(task("within"), "full", model)
    assert row["outcome"] == (order != "reversed")
    assert row["procedure"] == (order == "correct")


async def test_replayed_document_suffices_but_stale_route_fails() -> None:
    reuse = ScriptedModel(
        [[read("waiver")], [assistant_message("clarify")], [assistant_message("automatic")]]
    )
    row = await evaluate_workflow(task("reuse"), "compact", reuse, variant="intent")
    assert row["procedure"] and row["outcome"] and row["reads"] == 1
    assert row["requests"] == len(reuse.calls) == 3
    assert row["turns"][1]["delivered"] and not row["turns"][1]["reads"]
    stale = ScriptedModel(
        [
            [read("revision")],
            [lookup("J21")],
            [assistant_message("ferry_revised")],
            [function_call("lookup", {"route": "J21"}, call_id="stale")],
            [assistant_message("ferry_filed")],
        ]
    )
    row = await evaluate_workflow(task("switch"), "full", stale)
    assert row["turns"][0]["outcome"] and not row["turns"][1]["correct_actions"]
    assert not row["outcome"] and not row["procedure"]


async def test_direct_tool_and_exception_have_different_dependencies() -> None:
    raw = ScriptedModel([[read("initial")], [lookup("B71")], [assistant_message("ferry_filed")]])
    row = await evaluate_workflow(task("raw"), "full", raw)
    assert row["outcome"] and not row["procedure"] and not row["positive"]
    skipped = ScriptedModel(
        [[read("waiver")], [lookup("P13")], [assistant_message("ferry_waived")]]
    )
    row = await evaluate_workflow(task("exception"), "full", skipped)
    assert not row["outcome"] and not row["procedure"]


@pytest.mark.parametrize("mismatch", [False, True])
async def test_native_history_uses_only_this_trial_and_turn(
    monkeypatch: pytest.MonkeyPatch, mismatch: bool
) -> None:
    # ScriptedModel cannot exercise native resume arguments, event streams or ledger offsets.
    monkeypatch.setenv("OPENAI_API_KEY_SOURCE", "service-account")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-only")
    thread = "12345678-0123-4444-8123-123456789abc"
    roots = []

    async def execute(args: list[str], desk: Path, env: dict[str, str], prompt: str) -> str:
        index = len(roots)
        roots.append(desk.parent)
        assert "--ephemeral" not in args and "--strict-config" in args
        assert prompt == task("switch").steps[index].prompt
        if index:
            assert args[-3:] == ["resume", thread, "-"] and roots[0] == roots[1]
        with (desk.parent / "actions").open("a") as out:
            print(["J21", "B71"][index], file=out)
        events: list[dict[str, Any]] = [
            {
                "type": "thread.started",
                "thread_id": thread[:-1] + "f" if index and mismatch else thread,
            },
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": ["ferry_revised", "ferry_filed"][index]},
            },
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 13 + 7 * index,
                    "output_tokens": 3 + index,
                    "cached_input_tokens": 0,
                },
            },
        ]
        return "\n".join(map(json.dumps, events))

    monkeypatch.setattr(cli, "_execute", execute)
    if mismatch:
        with pytest.raises(ValueError, match="thread"):
            await cli.invoke(Path("cli"), "model", task("switch"))
    else:
        row = await cli.invoke(Path("cli"), "model", task("switch"))
        assert row["outcome"] and not row["target_seen"] and row["input_tokens"] == 20
        assert thread not in json.dumps(row)
    assert len(roots) == 2 and not roots[0].exists()


@pytest.mark.parametrize("parallel", [False, True])
async def test_exception_must_wait_for_the_decision(parallel: bool) -> None:
    calls = [[lookup("K42"), lookup("P13")]] if parallel else [[lookup("K42")], [lookup("P13")]]
    model = ScriptedModel([[read("waiver")], *calls, [assistant_message("ferry_waived")]])
    row = await evaluate_workflow(task("exception"), "full", model)
    assert row["outcome"]
    assert row["procedure"] is not parallel


def test_report_keeps_category_gaps_and_does_not_infer_from_repeated_recipes(
    tmp_path: Path,
) -> None:
    from integration_tests._skill_results import write_report

    cases = [task("raw"), task("switch")]
    manifest = {
        "protocol": 1,
        "suite": "p0",
        "cases": [c.name for c in cases],
        "models": ["test"],
        "arms": ["full-sdk", "codex"],
        "mode": "live",
        "prices": {},
        "codex_version": "0.179.0",
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    (tmp_path / "trials.jsonl").write_text("")
    result = write_report(tmp_path, cases, None)["models"]["test"]
    assert result["summaries"]["codex"]["categories"]["history"]["missing"] == [cases[1].name]
    pair = result["comparisons"]["full-sdk vs codex"]
    assert pair["decision"] == "descriptive" and pair["lower95"] is None
    assert cases[1].prompt in (tmp_path / "index.html").read_text(encoding="utf-8")
