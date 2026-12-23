"""Run the required coverage job with four workers followed by the serial tests."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import coverage

WORKERS = 4


def main() -> None:
    # A retry must never combine data left by an earlier failed attempt.
    with TemporaryDirectory(prefix="agents-coverage-") as directory:
        data = Path(directory) / ".coverage"
        options = "-o pythonpath=.github/scripts -p coverage_worker"
        env = {
            **os.environ,
            "COVERAGE_FILE": str(data),
            "PYTEST_XDIST_AUTO_NUM_WORKERS": str(WORKERS),
            "PYTEST_ADDOPTS": f"{options} --max-worker-restart=0",
        }
        env.pop("AGENTS_COVERAGE_SERIAL", None)
        subprocess.run(["make", "tests-parallel"], env=env, check=True)

        env["PYTEST_ADDOPTS"] = options
        env["AGENTS_COVERAGE_SERIAL"] = "1"
        subprocess.run(["make", "tests-serial"], env=env, check=True)

        combined = coverage.Coverage(data_file=str(data))
        combined.combine(strict=True)
        # Coverage can skip a corrupt file and still pass the percentage check.
        expected = {f"gw{i}" for i in range(WORKERS)} | {"serial"}
        measured = combined.get_data().measured_contexts()
        if measured != expected:
            raise SystemExit(f"Expected coverage from {sorted(expected)}, got {sorted(measured)}")
        combined.save()

        subprocess.run(["uv", "run", "coverage", "xml", "-o", "coverage.xml"], env=env, check=True)
        subprocess.run(
            ["uv", "run", "coverage", "report", "-m", "--fail-under=85"], env=env, check=True
        )


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
