"""Offline reports for fixed, matched SDK and Codex service trials."""

from __future__ import annotations

import html
import json
import math
from collections.abc import Sequence
from pathlib import Path
from statistics import fmean
from typing import Any

from ._skill_eval import Case
from ._skill_workflows import Workflow
from .skill_report import upper_bound

Row = dict[str, Any]
Records = dict[tuple[str, str, str], Row]


def read_run(directory: Path) -> tuple[Row, Records]:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest["protocol"] != 1:
        raise ValueError("Unknown skill benchmark protocol.")
    records: Records = {}
    with (directory / "trials.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            key = row["model"], row["arm"], row["case"]
            if key in records or any(
                v not in manifest[k] for k, v in zip(("models", "arms", "cases"), key, strict=True)
            ):
                raise ValueError("Unexpected or duplicate assignment in saved run.")
            if "error" not in row and type(row["outcome"]) is not bool:
                raise ValueError("Invalid outcome in saved run.")
            records[key] = row
    return manifest, records


def compatible(current: Row, other: Row, arms: list[str]) -> None:
    if any(current[k] != other[k] for k in ("protocol", "fixture", "cases")) or not (
        set(current["models"]) <= set(other["models"]) and set(arms) <= set(other["arms"])
    ):
        raise ValueError("Incompatible baseline. Check the fixtures, case set, models and arms.")


def summarize(group: list[Row], prices: list[float] | None, native: bool) -> Row:
    rows = [r for r in group if "error" not in r]
    seconds = sorted(r["seconds"] for r in rows)
    inputs = sum(r["input_tokens"] for r in rows)
    cached = sum(r["cached_tokens"] for r in rows)
    outputs = sum(r["output_tokens"] for r in rows)
    complete = len(rows) == len(group) and all(r["usage_complete"] for r in rows)
    cost = None
    if complete and prices:
        cost = ((inputs - cached) * prices[0] + cached * prices[1] + outputs * prices[2]) / 1e6
    good = sum(r["outcome"] for r in rows)
    result = {
        "assigned": len(group),
        "observed": len(rows),
        "outcomes": good,
        "accuracy": good / len(rows) if rows else None,
        "missing": [r["case"] for r in group if "error" in r],
        "input_tokens": inputs,
        "cached_tokens": cached,
        "output_tokens": outputs,
        "usage_complete": complete,
        "usd": cost,
        "usd_per_outcome": cost / good if cost is not None and good else None,
        "p95_seconds": seconds[math.ceil(len(rows) * 0.95) - 1] if rows else None,
    }
    if native:
        result["target_body_observed"] = sum(r["target_seen"] for r in rows)
    else:
        result.update(
            joint=sum(r["outcome"] and r["procedure"] for r in rows),
            false_reads=sum(not r["positive"] and r["reads"] > 0 for r in rows),
        )
    return result


def compare(candidate: list[Row], control: list[Row]) -> Row:
    """Bound the paired difference conservatively, grouping both translations."""
    families: dict[str, list[str]] = {}
    counts: dict[str, list[str]] = {
        key: [] for key in ("win", "loss", "both_pass", "both_fail", "missing")
    }
    for a, b in zip(candidate, control, strict=True):
        name = a["case"]
        if "error" in a or "error" in b:
            status = "missing"
        elif a["outcome"] == b["outcome"]:
            status = "both_pass" if a["outcome"] else "both_fail"
        else:
            status = "win" if a["outcome"] else "loss"
        counts[status].append(name)
        families.setdefault(name.rsplit("-", 1)[0], []).append(status)
    n = len(families)
    won = sum(all(x == "win" for x in pair) for pair in families.values())
    lost = sum("loss" in pair or "missing" in pair for pair in families.values())
    # Combine two 97.5% one-sided limits for a conservative 95% lower bound.
    lower = (
        1
        - float(upper_bound(n - won, n, alpha=0.025) or 0)
        - float(upper_bound(lost, n, alpha=0.025) or 0)
    )
    # Each intent has one vote, including those with an extra language probe.
    differences = [
        (group.count("win") - group.count("loss")) / len(group)
        for group in families.values()
        if "missing" not in group
    ]
    delta = fmean(differences) if differences else None
    decision = "inconclusive"
    if not counts["missing"]:
        if lower > 0:
            decision = "superior"
        elif lower > -0.02:
            decision = "non-inferior"
    return dict(**counts, delta=delta, lower95=lower, decision=decision, families=n)


def _table(columns: list[str], rows: list[list[Any]]) -> str:
    def display(v: Any) -> str:
        if v is None:
            return "-"
        return html.escape(f"{v:.6g}" if isinstance(v, float) else str(v))

    head = "".join(f"<th>{display(c)}</th>" for c in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{display(x)}</td>" for x in row) + "</tr>" for row in rows
    )
    return f"<div><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def write_report(directory: Path, cases: Sequence[Case | Workflow], baseline: Path | None) -> Row:
    manifest, rows = read_run(directory)
    sdk = [arm for arm in manifest["arms"] if arm != "codex"]
    previous: Row = {}
    before: Records = {}
    if baseline:
        previous, before = read_run(baseline)
        compatible(manifest, previous, sdk)

    def group(data: Records, model: str, arm: str) -> list[Row]:
        return [data.get((model, arm, c.name), {"case": c.name, "error": "absent"}) for c in cases]

    result: Row = {
        "manifest": manifest,
        "baseline": str(baseline) if baseline else None,
        "previous_codex_version": previous.get("codex_version"),
        "models": {},
    }
    totals = []
    contrasts = []
    detail = []
    by_category = []
    workflow = isinstance(cases[0], Workflow)
    categories = sorted({c.category for c in cases})
    for model in manifest["models"]:
        arms = {arm: group(rows, model, arm) for arm in manifest["arms"]}
        scores = {}
        comparisons = {}
        for arm, records in arms.items():
            value = summarize(records, manifest["prices"].get(model), arm == "codex")
            scores[arm] = value
            if workflow:
                value["categories"] = {}
                for category in categories:
                    selected = [
                        r for c, r in zip(cases, records, strict=True) if c.category == category
                    ]
                    stats = summarize(selected, manifest["prices"].get(model), arm == "codex")
                    value["categories"][category] = stats
                    by_category.append(
                        [
                            model,
                            category,
                            arm,
                            stats["observed"],
                            stats["outcomes"],
                            stats.get("joint"),
                            stats.get("false_reads"),
                            len(stats["missing"]),
                        ]
                    )
            totals.append(
                [
                    model,
                    arm,
                    value["assigned"],
                    value["observed"],
                    value["outcomes"],
                    f"{value['accuracy']:.1%}" if value["observed"] else "-",
                    value.get("joint"),
                    value.get("false_reads"),
                    value["input_tokens"],
                    value["cached_tokens"],
                    value["output_tokens"],
                    value["p95_seconds"],
                    value["usd"],
                    value["usd_per_outcome"],
                ]
            )
            controls = {}
            if arm != "codex":
                if "codex" in arms:
                    controls["codex"] = arms["codex"]
                if arm != "full-sdk":
                    controls["full-sdk"] = arms["full-sdk"]
            reused = arm == "codex" and manifest["mode"] == "reuse"
            if baseline and arm in previous["arms"] and not reused:
                controls["previous " + arm] = group(before, model, arm)
            for other, reference in controls.items():
                label = f"{arm} vs {other}"
                pair = compare(records, reference)
                if workflow:
                    # Repeated recipes across domains are correlated by construction.
                    pair.update(lower95=None, decision="descriptive")
                comparisons[label] = pair
                contrasts.append(
                    [
                        model,
                        label,
                        len(pair["win"]),
                        len(pair["loss"]),
                        len(pair["missing"]),
                        pair["delta"],
                        pair["lower95"],
                        pair["decision"],
                    ]
                )
        result["models"][model] = {"summaries": scores, "comparisons": comparisons}
        for i, c in enumerate(cases):

            def mark(r: Row) -> str:
                if "error" in r:
                    return "Missing"
                if not r["outcome"]:
                    return "Failed"
                return "Outcome only" if r.get("procedure") is False else "Passed"

            detail.append(
                [model, c.name, c.category, c.prompt, *(mark(a[i]) for a in arms.values())]
            )
    page = """<!doctype html><html lang="en"><meta charset="utf-8"><title>Skill evaluation</title>
<style>body{font:15px system-ui;color:#173742;margin:3%;background:#f7f9f6}
div{overflow:auto;max-height:65vh}table{border-collapse:collapse;background:white;width:100%}
th,td{padding:9px;text-align:left;border-bottom:1px solid #dce7e7;font-variant-numeric:tabular-nums}
th{position:sticky;top:0;background:#165654;color:white}tr:hover{background:#e4f4f1}</style>
<h1>Skill evaluation</h1>"""
    version = html.escape(str(manifest["codex_version"] or "off"))
    page += (
        f"<p>Run {html.escape(directory.name)} · Codex {version} · "
        f"{html.escape(manifest['mode'])}</p>"
        "<p>Outcomes require the exact answer and lookup sequence. Joint also checks SDK "
        "procedure. Native file reads cannot establish delivery. Missing or unmetered trials "
        "suppress cost.</p>"
    )
    if baseline:
        old_version = html.escape(str(previous.get("codex_version") or "off"))
        page += f"<p>Baseline {html.escape(baseline.name)} · Codex {old_version}</p>"
    if manifest["mode"] == "reuse":
        page += "<p>Codex metrics are historical. No new CLI requests were made.</p>"
    page += _table(
        [
            "Model",
            "Arm",
            "Assigned",
            "Scored",
            "Outcomes",
            "Accuracy",
            "Joint",
            "False reads",
            "Input",
            "Cached",
            "Output",
            "p95 s",
            "USD",
            "USD/outcome",
        ],
        totals,
    )
    if workflow:
        page += (
            "<h2>Workflow results</h2><p>Every turn must pass. Prompts separated by / "
            "share history. Repeated recipes across domains preclude independent-case bounds.</p>"
        )
        page += _table(
            ["Model", "Type", "Arm", "Scored", "Outcomes", "Joint", "False reads", "Missing"],
            by_category,
        )
    page += (
        "<h2>Paired outcomes</h2><p>Differences are fractions, candidate minus control. "
        "Delta weights complete intents equally. The lower limit groups translations. "
        "The non-inferiority margin is 0.02. "
        "Related templates limit generalization.</p>"
    )
    page += _table(
        ["Model", "Comparison", "Wins", "Losses", "Missing", "Delta", "Lower 95%", "Decision"],
        contrasts,
    )
    page += "<h2>Individual tasks</h2>" + _table(
        ["Model", "Case", "Type", "Request", *manifest["arms"]], detail
    )
    (directory / "index.html").write_text(page + "</html>", encoding="utf-8")
    (directory / "report.json").write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    return result
