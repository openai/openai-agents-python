"""Check offline replay of the opt-in measurements."""

import json
from pathlib import Path

import pytest

from integration_tests._skill_panel import assignments
from integration_tests.skill_report import load_rows, paired, report, upper_bound


def test_panel_membership_and_repeats() -> None:
    sizes = {"standard": 88, "dev": 176, "transfer": 420, "repeat": 144, "scale": 72}
    for panel, count in sizes.items():
        trials = assignments(panel)
        assert len(trials) == len({t.id for t in trials}) == count
        assert all(t.expanded == (panel == "scale") for t in trials)
    matched = {t.case for t in assignments("scale")}
    assert len(matched) == 18
    assert {c.name for c in matched if c.name.endswith("-ja")} == {
        "transfer-22-ja",
        "transfer-37-ja",
    }
    assert matched < {t.case for t in assignments("transfer")}
    assert {t.attempt for t in assignments("repeat")} == {2, 3}
    for attempt in (2, 3):
        assert {t.case for t in assignments("repeat") if t.attempt == attempt} == matched


def test_binomial_limit_requires_enough_independent_negatives() -> None:
    assert upper_bound(0, 0) is None
    assert upper_bound(0, 6) == pytest.approx(0.393038, abs=1e-6)
    assert upper_bound(0, 60) == pytest.approx(0.048703, abs=1e-6)
    one_error = upper_bound(1, 60)
    assert one_error is not None and one_error > 0.05


def test_paired_scores_keep_translations_and_draws_together() -> None:
    trials = [t for t in assignments("repeat") if t.catalog == "full" and t.variant == "sdk"]
    hit = {"first_correct": True}
    miss = {"first_correct": False}
    pairs = [(t, miss, hit) for t in trials if t.case.target]
    result = paired(pairs, "first_correct")
    assert result["complete_families"] == 6
    assert result["delta"] == result["lower95"] == 1
    pairs.sort(key=lambda pair: pair[0].case.name)
    assert pairs[0][0].case.name == "transfer-01-en"
    partial = paired([(pairs[0][0], hit, None), *pairs[1:]], "first_correct")
    assert partial["complete_families"] == 5
    assert partial["missing_sensitivity"] == pytest.approx([10 / 12, 11 / 12])


def test_scorecard_reads_pytest_output_without_hiding_missing_data(tmp_path: Path) -> None:
    log = tmp_path / "trials.log"
    lines = []
    for t in assignments("transfer"):
        if t.catalog != "full" or t.variant != "sdk" or not t.case.name.endswith("-en"):
            continue
        positive = t.case.target is not None
        row = {
            "model": "test",
            "panel": "transfer",
            "case": t.case.name,
            "catalog": "full",
            "variant": "sdk",
            "attempt": 1,
            "positive": positive,
            "exhausted": False,
            "reads": int(positive),
            "browses": 0,
            "delivered": positive,
            "first_correct": True,
            "outcome": True,
            "procedure": True,
            "seconds": 2,
            "input_tokens": 100,
            "cached_tokens": 80,
            "output_tokens": 10,
            "requests": 2,
            "usage_complete": True,
        }
        lines.append(".skill-eval " + json.dumps(row))
    log.write_text("\n".join(["pytest", *lines]), encoding="utf-8")
    rows = load_rows(log, "transfer", "test")
    summary = report("transfer", rows, (2, 1, 4), baseline=rows)
    english = summary["summaries"]["transfer/full-sdk/en"]
    assert english["successes"] == 96
    assert english["cost_per_success"] == pytest.approx(160 / 1e6)
    japanese = summary["summaries"]["transfer/full-sdk/ja"]
    assert len(japanese["missing"]) == 9
    assert japanese["cost_per_success"] is None
    assert japanese["false_upper95"] is None
    assert (
        summary["comparisons"]["transfer/full-sdk vs baseline"]["success"]["complete_families"]
        == 87
    )
    key = next(iter(rows))
    rows[key]["usage_complete"] = False
    partial = report("transfer", rows, (2, 1, 4))["summaries"]["transfer/full-sdk/en"]
    assert partial["incomplete_usage"] == [key]
    assert partial["cost_per_success"] is None
    assert partial["successes"] == 96
    log.write_text("\n".join([*lines, lines[0]]), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_rows(log, "transfer", "test")
