"""Compare SDK skill use with Codex on synthetic, paired service requests."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import random
import re
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from openai import AsyncOpenAI

from agents import OpenAIResponsesModel
from agents.skills import _binding as skill_binding, _instructions as skill_instructions

from . import _skill_codex, _skill_service
from ._skill_eval import DATA, Case, cases, evaluate
from ._skill_results import Records, Row, compatible, read_run, write_report
from ._skill_workflows import PANELS, Workflow, catalog_for, evaluate_workflow, workflows

ROOT = Path(".tmp/skill-benchmarks")
# Standard short-context USD per million tokens on 2026-12-22, in input/cached/output order.
PRICES = {
    "gpt-6-luna": [0.1, 0.01, 0.5],
    "gpt-6.1-terra": [1, 0.05, 5],
    "gpt-6.2-sol": [2, 0.10, 10],
    "gpt-6.3-astra": [8, 0.40, 40],
}


def workload(suite: str) -> Sequence[Case | Workflow]:
    if suite in PANELS:
        return workflows(suite)
    tasks = cases("transfer")
    if suite == "all":
        return tasks
    # Include a lookup, a policy boundary and an unrelated task with two Japanese probes.
    return [t for t in tasks if t.name.split("-")[1] in ("07", "13", "49")]


def fixture(suite: str = "all") -> str:
    h = hashlib.sha256()
    if suite in PANELS:
        payload = [
            _skill_service.DESK_RULES,
            _skill_service.DESCRIPTION,
            [asdict(c) for c in workflows(suite)],
        ]
        for panel in PANELS[suite]:
            payload.extend(
                [
                    _skill_service.records(panel),
                    [(k, v.description, v.markdown) for k, v in catalog_for(panel).items()],
                ]
            )
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    for path in (DATA / "transfer.tsv", _skill_service.SERVICES):
        h.update(path.read_bytes())
    h.update(_skill_service.INSTRUCTIONS.encode())
    h.update(_skill_service.DESCRIPTION.encode())
    return h.hexdigest()


def rates(path: Path | None) -> dict[str, list[float]]:
    if not path:
        return PRICES
    prices = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(prices, dict) or not all(
        isinstance(v, list)
        and len(v) == 3
        and all(type(x) in (float, int) and math.isfinite(x) and x >= 0 for x in v)
        for v in prices.values()
    ):
        raise ValueError("Use a JSON object with three nonnegative rates per model.")
    return prices


def revision() -> str:
    try:
        git = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            env={"PATH": os.environ["PATH"]},
            check=False,
        )
        return git.stdout.strip() if git.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


async def collect(
    directory: Path,
    manifest: Row,
    tasks: Sequence[Case | Workflow],
    binary: Path | None,
    reuse: Records,
) -> int:
    work = [
        (model, c, arm)
        for model in manifest["models"]
        for c in tasks
        for arm in manifest["arms"]
        if arm != "codex" or binary is not None
    ]
    random.Random(6324).shuffle(work)
    errors = 0
    done = 0
    async with AsyncOpenAI(
        max_retries=0, base_url="https://api.openai.com/v1", timeout=90
    ) as client:
        with (directory / "trials.jsonl").open("x", encoding="utf-8") as out:
            # Keep completed controls even if the live trial queue stops early.
            if reuse:
                for model in manifest["models"]:
                    for case in tasks:
                        print(
                            json.dumps(reuse[model, "codex", case.name], allow_nan=False), file=out
                        )
                out.flush()

            async def worker() -> None:
                nonlocal errors, done
                while work and errors < 5:
                    model, c, arm = work.pop()
                    try:
                        if arm == "codex" and binary is not None:
                            row = await _skill_codex.invoke(binary, model, c)
                        else:
                            row = await (
                                evaluate_workflow if isinstance(c, Workflow) else evaluate
                            )(
                                c,
                                "compact" if arm.startswith("compact-") else "full",
                                OpenAIResponsesModel(model, client),
                                variant="intent" if arm.endswith("-intent") else "sdk",
                            )
                    except Exception as exc:
                        # Retain failed assignments without logging provider messages or payloads.
                        row = {"error": type(exc).__name__}
                        errors += 1
                    row.update(model=model, arm=arm, case=c.name)
                    print(json.dumps(row, allow_nan=False), file=out, flush=True)
                    done += 1
                    if done % 20 == 0 or "error" in row:
                        print(f"{done} completed, {errors} errors", flush=True)

            await asyncio.gather(*(worker() for _ in range(manifest["jobs"])))
    return errors


def run(args: argparse.Namespace) -> int:
    if not args.dry_run and (
        os.environ.get("OPENAI_API_KEY_SOURCE") != "service-account"
        or "OPENAI_API_KEY" not in os.environ
    ):
        raise SystemExit("Refusing to use a non-service-account OpenAI API key.")
    if len(set(args.models)) != len(args.models) or not all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", m) for m in args.models
    ):
        raise ValueError("Use distinct OpenAI model IDs.")
    if not 1 <= args.jobs <= 32:
        raise ValueError("Choose between 1 and 32 workers.")
    if args.codex_version not in (None, "latest") and not _skill_codex.VERSION.fullmatch(
        args.codex_version
    ):
        raise ValueError("Use latest or an exact Codex release.")
    tasks = workload(args.suite)
    arms = ["full-sdk"]
    if args.matrix:
        arms.extend(["compact-sdk", "full-intent", "compact-intent"])
    mode = "sdk-only" if args.sdk_only else "reuse" if args.reuse_codex else "live"
    native = (args.codex_version or "latest") if mode == "live" else None
    prices = rates(args.prices)
    manifest: Row = {
        "protocol": 1,
        "fixture": fixture(args.suite),
        "suite": args.suite,
        "cases": [c.name for c in tasks],
        "models": args.models,
        "arms": arms.copy(),
        "jobs": args.jobs,
        "mode": mode,
        "requested_version": native,
        "codex_version": None,
        "prices": {m: prices[m] for m in args.models if m in prices},
        "price_source": "custom" if args.prices else "2026-12-22 standard",
    }
    if args.baseline:
        previous, _ = read_run(args.baseline)
        compatible(manifest, previous, arms)
    reuse: Records = {}
    if not args.sdk_only:
        manifest["arms"].append("codex")
    if args.reuse_codex:
        old, reuse = read_run(args.reuse_codex)
        compatible(manifest, old, ["codex"])
        if not old["codex_version"] or any(
            "error" in reuse.get((m, "codex", c.name), {"error": "absent"})
            for m in args.models
            for c in tasks
        ):
            raise ValueError("The saved Codex reference is incomplete.")
        manifest.update(codex_version=old["codex_version"], reference=str(args.reuse_codex))
    size = len(tasks) * len(args.models)
    print(
        f"{size * len(arms)} SDK trials, {size if native else 0} new Codex trials. "
        f"Codex {native or manifest['codex_version'] or 'off'}",
        flush=True,
    )
    if args.dry_run:
        return 0
    if native and os.name != "posix":
        raise ValueError("Native trials require a POSIX host.")
    with tempfile.TemporaryDirectory(prefix="skill-cli-") as tmp:
        binary = None
        if native:
            binary, manifest["codex_version"] = _skill_codex.install(Path(tmp).resolve(), native)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        manifest.update(
            revision=revision(),
            started=stamp,
            sdk_guidance=hashlib.sha256(
                b"\0".join(
                    Path(inspect.getfile(module)).read_bytes()
                    for module in (skill_instructions, skill_binding)
                )
            ).hexdigest(),
        )
        directory = args.root / stamp
        directory.mkdir(parents=True, mode=0o700)
        print(f"Run {directory} with Codex {manifest['codex_version'] or 'off'}", flush=True)
        (directory / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        level = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            errors = asyncio.run(collect(directory, manifest, tasks, binary, reuse))
        finally:
            logging.disable(level)
    write_report(directory, tasks, args.baseline)
    print(directory / "index.html")
    return int(bool(errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("run", help="Paid comparison unless --dry-run is set.")
    launch.add_argument("--models", nargs="+", required=True)
    launch.add_argument("--suite", choices=["all", "smoke", *PANELS], default="all")
    launch.add_argument("--jobs", type=int, default=4)
    launch.add_argument(
        "--matrix", action="store_true", help="Also run Compact and the intent variants."
    )
    launch.add_argument(
        "--prices", type=Path, help="JSON rates by model in input, cached, output order."
    )
    launch.add_argument("--dry-run", action="store_true")
    mode = launch.add_mutually_exclusive_group()
    mode.add_argument("--codex-version", help="Exact release or latest (default).")
    mode.add_argument("--reuse-codex", type=Path, metavar="RUN")
    mode.add_argument("--sdk-only", action="store_true")
    replay = commands.add_parser("report", help="Regenerate a local report without model calls.")
    replay.add_argument("directory", type=Path)
    history = commands.add_parser("history", help="List saved runs.")
    for cmd in (launch, history):
        cmd.add_argument("--root", type=Path, default=ROOT)
    for cmd in (launch, replay):
        cmd.add_argument("--baseline", type=Path, metavar="RUN")
    args = parser.parse_args()
    try:
        if args.command == "run":
            return run(args)
        if args.command == "history":
            for path in sorted(args.root.glob("*/manifest.json")):
                m = json.loads(path.read_text(encoding="utf-8"))
                print(
                    path.parent,
                    m["revision"][:12],
                    m["suite"],
                    m["mode"],
                    m["codex_version"],
                    *m["models"],
                )
            return 0
        manifest, _ = read_run(args.directory)
        tasks = workload(manifest["suite"])
        if manifest["fixture"] != fixture(manifest["suite"]) or manifest["cases"] != [
            t.name for t in tasks
        ]:
            raise ValueError("The saved workload differs from this checkout.")
        write_report(args.directory, tasks, args.baseline)
        print(args.directory / "index.html")
        return 0
    except (ValueError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
