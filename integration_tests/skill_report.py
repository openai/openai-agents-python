"""Score one model and panel from local pytest output, without contacting a provider."""

from __future__ import annotations

import argparse
import json
import math
import random
from collections import defaultdict
from pathlib import Path
from statistics import fmean
from typing import Any

from ._skill_panel import PANELS, Trial, assignments

Row = dict[str, Any]
Prices = tuple[float, float, float]


def load_rows(path: Path, panel: str, model: str) -> dict[str, Row]:
    expected = {trial.id: trial for trial in assignments(panel)}
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        _, marker, payload = line.partition("skill-eval ")
        if not marker:
            continue
        row = json.loads(payload)
        if row["model"] != model or row["panel"] != panel:
            continue
        key = f"{row['case']}-{row['catalog']}-{row['variant']}-{row['attempt']}"
        if key not in expected or key in rows:
            raise ValueError(f"Unexpected or duplicate assignment: {key}")
        trial = expected[key]
        if row["positive"] != (trial.case.target is not None):
            raise ValueError(f"Label mismatch: {key}")
        rows[key] = row
    if not rows:
        raise ValueError("No measurements for this model and panel.")
    return rows


def success(row: Row) -> bool:
    if row["exhausted"]:
        return False
    if row["outcome"] is None:
        return row["first_correct"]
    return row["procedure"] and row["outcome"]


def upper_bound(errors: int, n: int, *, alpha: float = 0.05) -> float | None:
    """One-sided exact binomial bound for independent negative intents."""
    if not n:
        return None
    if errors == n:
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(48):
        p = (low + high) / 2
        cdf = sum(math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(errors + 1))
        if cdf > alpha:
            low = p
        else:
            high = p
    return high


def summarize(trials: list[Trial], rows: dict[str, Row], prices: Prices | None) -> Row:
    observed = [rows[t.id] for t in trials if t.id in rows]
    negatives = [r for r in observed if not r["positive"]]
    positives = [r for r in observed if r["positive"]]
    false_reads = sum(r["reads"] > 0 for r in negatives)
    passed = sum(success(r) for r in observed)
    latencies = sorted(r["seconds"] for r in observed)
    inputs = sum(r["input_tokens"] for r in observed)
    cached = sum(r["cached_tokens"] for r in observed)
    outputs = sum(r["output_tokens"] for r in observed)
    cost = None
    if prices:
        cost = ((inputs - cached) * prices[0] + cached * prices[1] + outputs * prices[2]) / 1e6
    complete = len(observed) == len(trials)
    incomplete_usage = [t.id for t in trials if t.id in rows and not rows[t.id]["usage_complete"]]
    routing = trials[0].case.answer is None
    return {
        "assigned": len(trials),
        "missing": [t.id for t in trials if t.id not in rows],
        "exhausted": sum(r["exhausted"] for r in observed),
        "positive_observed": len(positives),
        "first_hits": sum(r["first_correct"] for r in positives),
        "delivered": sum(r["delivered"] for r in positives),
        "negative_observed": len(negatives),
        "false_reads": false_reads,
        "false_upper95": upper_bound(false_reads, len(negatives))
        if complete and len({r["case"] for r in negatives}) == len(negatives)
        else None,
        "browses": sum(r["browses"] for r in observed),
        "negative_abstentions": sum(r["abstained"] is True for r in negatives) if routing else None,
        "procedures": None if routing else sum(r["procedure"] for r in observed),
        "outcomes": None if routing else sum(r["outcome"] for r in observed),
        "successes": passed,
        "requests": sum(r["requests"] for r in observed),
        "input_tokens": inputs,
        "cached_tokens": cached,
        "output_tokens": outputs,
        "incomplete_usage": incomplete_usage,
        "observed_cost": cost,
        "cost_per_success": cost / passed
        if cost is not None and passed and complete and not incomplete_usage
        else None,
        "p95_seconds": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
    }


def paired(pairs: list[tuple[Trial, Row | None, Row | None]], metric: str) -> Row:
    """Positive differences favor the candidate. Keep all translations and draws together."""
    families: dict[str, list[int | None]] = defaultdict(list)
    bounds: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for trial, left, right in pairs:
        if metric == "first_correct" and trial.case.target is None:
            continue

        def point(row: Row) -> int:
            return int(success(row) if metric == "success" else row[metric])

        a = point(left) if left else None
        b = point(right) if right else None
        family = trial.case.name.rsplit("-", 1)[0]
        worst = (b if b is not None else 0) - (a if a is not None else 1)
        best = (b if b is not None else 1) - (a if a is not None else 0)
        bounds[family].append((worst, best))
        families[family].append(None if a is None or b is None else b - a)
    # Drop entire incomplete families only from the paired interval, never from coverage.
    differences = [
        fmean(x for x in group if x is not None) for group in families.values() if None not in group
    ]
    # Weight each intent equally even when some have a second language or extra draws.
    result: Row = {
        "families": len(families),
        "complete_families": len(differences),
        "missing_sensitivity": [
            fmean(fmean(pair[i] for pair in group) for group in bounds.values()) for i in (0, 1)
        ]
        if bounds
        else None,
    }
    if differences:
        rng = random.Random(6324)
        draws = sorted(fmean(rng.choices(differences, k=len(differences))) for _ in range(2000))
        result.update(delta=fmean(differences), lower95=draws[99], upper95=draws[1900])
    return result


def report(
    panel: str,
    rows: dict[str, Row],
    prices: Prices | None = None,
    baseline: dict[str, Row] | None = None,
) -> Row:
    groups: dict[tuple[str, str], list[Trial]] = defaultdict(list)
    for trial in assignments(panel):
        stage = trial.case.name.split("-")[0]
        groups[stage, f"{trial.catalog}-{trial.variant}"].append(trial)
    summaries = {}
    comparisons = {}
    for (stage, arm), trials in groups.items():
        for language in ("en", "ja"):
            subset = [t for t in trials if t.case.name.endswith("-" + language)]
            summaries[f"{stage}/{arm}/{language}"] = summarize(subset, rows, prices)
        metrics = ["first_correct", "success"]
        if stage != "selection":
            metrics.append("outcome")
        if baseline is not None:
            before = [(t, baseline.get(t.id), rows.get(t.id)) for t in trials]
            comparisons[f"{stage}/{arm} vs baseline"] = {k: paired(before, k) for k in metrics}
        if arm == "full-sdk":
            continue
        control = "compact-sdk" if arm == "compact-intent" else "full-sdk"
        base = {(t.case.name, t.attempt): rows.get(t.id) for t in groups[stage, control]}
        pairs = [(t, base[t.case.name, t.attempt], rows.get(t.id)) for t in trials]
        comparisons[f"{stage}/{arm} vs {control}"] = {k: paired(pairs, k) for k in metrics}
    return {"summaries": summaries, "comparisons": comparisons}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--panel", required=True, choices=PANELS)
    parser.add_argument("--baseline", type=Path, help="Earlier log with identical cases and model.")
    parser.add_argument("--prices", type=float, nargs=3, metavar=("INPUT", "CACHED", "OUTPUT"))
    args = parser.parse_args()
    rows = load_rows(args.log, args.panel, args.model)
    baseline = load_rows(args.baseline, args.panel, args.model) if args.baseline else None
    result = report(args.panel, rows, args.prices, baseline)
    print(
        json.dumps({"model": args.model, "panel": args.panel, **result}, indent=2, sort_keys=True)
    )


if __name__ == "__main__":
    main()
