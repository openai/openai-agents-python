"""Compare the coverage target with four xdist workers followed by the serial tests."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import coverage

WORKERS = 4


def outcomes(*reports: Path) -> dict[tuple[str, str], str]:
    results = {}
    for report in reports:
        for case in ElementTree.parse(report).iter("testcase"):
            key = (case.attrib["classname"], case.attrib["name"])
            if key in results or case.find("failure") is not None or case.find("error") is not None:
                raise SystemExit(f"Duplicate or failed test: {key}")
            results[key] = "passed" if case.find("skipped") is None else "skipped"
    return results


def statements(report: Path) -> dict[tuple[str, int], bool]:
    return {
        (source.attrib["filename"], int(line.attrib["number"])): int(line.attrib["hits"]) > 0
        for source in ElementTree.parse(report).iter("class")
        for line in source.iter("line")
    }


def parallel_coverage(directory: Path) -> None:
    data = directory / ".coverage"
    options = "-o pythonpath=.github/scripts -p coverage_worker"
    env = {**os.environ, "COVERAGE_FILE": str(data), "PYTEST_XDIST_AUTO_NUM_WORKERS": str(WORKERS)}
    env["PYTEST_ADDOPTS"] = f"{options} --max-worker-restart=0 --junitxml={directory}/workers.xml"
    subprocess.run(["make", "tests-parallel"], env=env, check=True)
    env["PYTEST_ADDOPTS"] = f"{options} --junitxml={directory}/serial.xml"
    env["AGENTS_COVERAGE_SERIAL"] = "1"
    subprocess.run(["make", "tests-serial"], env=env, check=True)

    # The percentage can still pass if coverage skips an unreadable data file.
    combined = coverage.Coverage(data_file=str(data))
    combined.combine(strict=True)
    expected = {f"gw{i}" for i in range(WORKERS)} | {"serial"}
    measured = combined.get_data().measured_contexts()
    if measured != expected:
        raise SystemExit(f"Expected coverage from {sorted(expected)}, got {sorted(measured)}")
    combined.save()
    subprocess.run(
        ["uv", "run", "coverage", "xml", "-o", directory / "parallel.xml"], env=env, check=True
    )
    subprocess.run(
        ["uv", "run", "coverage", "report", "-m", "--fail-under=85"], env=env, check=True
    )


def compare(directory: Path) -> None:
    baseline = directory / "baseline.xml"
    env = {
        **os.environ,
        "COVERAGE_FILE": str(directory / ".coverage-baseline"),
        "PYTEST_ADDOPTS": f"--junitxml={baseline}",
    }
    start = time.monotonic()
    subprocess.run(["make", "coverage"], env=env, check=True)
    serial_seconds = time.monotonic() - start
    serial_tests = outcomes(baseline)
    serial_lines = statements(Path("coverage.xml"))

    start = time.monotonic()
    parallel_coverage(directory)
    parallel_seconds = time.monotonic() - start
    parallel_tests = outcomes(directory / "workers.xml", directory / "serial.xml")
    parallel_lines = statements(directory / "parallel.xml")

    if not serial_tests or serial_tests != parallel_tests:
        diff = serial_tests.items() ^ parallel_tests.items()
        raise SystemExit(
            f"Test outcomes differ: {len(diff)} entries. First differences: {sorted(diff)[:5]}"
        )
    if not serial_lines or serial_lines.keys() != parallel_lines.keys():
        raise SystemExit("The two coverage reports measured different statements.")

    passed = sum(status == "passed" for status in serial_tests.values())
    summary = [
        "## Python 3.14 coverage",
        "",
        f"Both runs passed {passed} tests and skipped {len(serial_tests) - passed}.",
        "",
        "| Run | Seconds | Covered statements |",
        "| --- | ---: | ---: |",
        f"| Serial | {serial_seconds:.1f} | {sum(serial_lines.values())} / {len(serial_lines)} |",
        f"| {WORKERS} workers then serial | {parallel_seconds:.1f} | "
        f"{sum(parallel_lines.values())} / {len(parallel_lines)} |",
        "",
    ]
    for label, lines, other in [
        ("Serial", serial_lines, parallel_lines),
        ("Parallel", parallel_lines, serial_lines),
    ]:
        only = sorted(key for key, hit in lines.items() if hit and not other[key])
        summary.append(f"- Statements covered only in the {label.lower()} run: {len(only)}")
        for path, number in only:
            print(f"{label} only: {path}:{number}")

    report = "\n".join(summary)
    print(report)
    if destination := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(destination).open("a", encoding="utf-8") as output:
            print(report, file=output)


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        compare(Path(temp))
