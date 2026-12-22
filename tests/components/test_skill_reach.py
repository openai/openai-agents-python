"""Keep selection probes offline, including when the optional scorer is installed."""

from __future__ import annotations

from pathlib import Path

import pytest

from agents.testing import ScriptedModel, assistant_message, function_call
from integration_tests._skill_eval import selection_skills
from integration_tests.skill_reach import Read, Trace, probe, sdk_runtime, selection_study


def recovery() -> ScriptedModel:
    return ScriptedModel(
        [
            [function_call("list_skills", {}, call_id="list")],
            [function_call("read_skill", {"skill_name": "gh-address-comments"}, call_id="wrong")],
            [function_call("read_skill", {"skill_name": "gh-fix-ci"}, call_id="right")],
            [assistant_message("Done")],
        ]
    )


async def test_recovery_preserves_order_and_excludes_listing() -> None:
    trace = await probe(selection_skills(), "Check failed builds", recovery(), catalog="compact")
    assert trace.tools == ("list_skills", "read_skill", "read_skill")
    assert trace.selections == ("gh-address-comments", "gh-fix-ci")
    assert trace.reads == (Read("gh-address-comments", True, True), Read("gh-fix-ci", True, True))
    assert trace.turns == 4 and not trace.exhausted


async def test_unknown_attempt_and_abstention_are_distinct() -> None:
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": "unlisted-value"}, call_id="unknown")],
            [assistant_message("Done")],
        ]
    )
    unknown = await probe(selection_skills(), "Look up", model)
    assert unknown.reads == (Read(None, False, False),)
    assert unknown.selections == ("<unknown>",)
    abstained = await probe(
        selection_skills(), "Ask first", ScriptedModel([[assistant_message("Which?")]])
    )
    assert not abstained.selections and not abstained.exhausted


async def test_last_read_can_finish_without_reaching_a_model() -> None:
    trace = await probe(
        selection_skills(), "Check failed builds", recovery(), catalog="compact", max_turns=3
    )
    assert trace.exhausted and trace.turns == 3
    assert trace.reads == (Read("gh-address-comments", True, True), Read("gh-fix-ci", True, False))


def test_official_reach_scores_recovery_and_separates_errors(tmp_path: Path) -> None:
    metrics = pytest.importorskip("reach.metrics")
    traces: list[Trace] = []

    def record(query: str, trace: Trace) -> None:
        traces.append(trace)
        if len(traces) == 3:
            raise TypeError("A failed observation must not replay the probe.")

    runtime = sdk_runtime("scripted", catalog="compact", model_factory=recovery, record=record)
    study = selection_study(tmp_path, runtime)
    report = metrics.classification_report(study.results, study.query_set.queries)
    assert len(traces) == len(study.results) == 29
    assert report.errors == 1 and report.scored == 28
    assert report.entrypoint_hits == 1 and report.trajectory_hits == 2
    assert {r.error for r in study.results if r.error} == {"TypeError"}
    assert all(len(r.observed_catalog) == 39 for r in study.results)


def test_official_reach_distinguishes_initial_disclosure_without_browsing(tmp_path: Path) -> None:
    metrics = pytest.importorskip("reach.metrics")

    def abstain() -> ScriptedModel:
        return ScriptedModel([[assistant_message("Please clarify.")]])

    full = selection_study(tmp_path / "full", sdk_runtime("scripted", model_factory=abstain))
    compact = selection_study(
        tmp_path / "compact", sdk_runtime("scripted", catalog="compact", model_factory=abstain)
    )
    for study, disclosure in [(full, "full"), (compact, "name_only_elided")]:
        targets = {q.query_id for q in study.query_set.queries if q.expected_skill}
        assert {r.disclosure_state for r in study.results if r.query_id in targets} == {disclosure}
        assert all(len(r.observed_catalog) == 39 and not r.observed_tools for r in study.results)
        report = metrics.classification_report(study.results, study.query_set.queries)
        assert report.scored == 29 and report.entrypoint_hits == report.trajectory_hits == 8
