"""Reproduce a reported bug, upgrade one installed plugin, and verify the fix."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
PACKAGE = "agents-example-turn-note"
REDACTOR = "agents-example-redactor"


def build(source: Path, out: Path) -> Path:
    subprocess.run(["uv", "build", "--wheel", source, "--out-dir", out], check=True)
    (wheel,) = out.glob("*.whl")
    return wheel


def versions(python: Path) -> dict[str, str]:
    data = subprocess.check_output(["uv", "pip", "list", "--python", python, "--format=json"])
    return {item["name"]: item["version"] for item in json.loads(data)}


def run(work: Path, sdk: Path, redactor: Path) -> None:
    # Recreate 1.0.0 only in the temporary build directory.
    old = work / "old"
    shutil.copytree(HERE / "src", old / "src")
    for name in ("pyproject.toml", "README.md"):
        shutil.copy(HERE / name, old)
    module = old / "src/example_turn_note/__init__.py"
    source = module.read_text(encoding="utf-8")
    source = source.replace('__version__ = "1.0.1.post1"', '__version__ = "1.0.0"')
    module.write_text(source.replace("ctx.turn == turn", "ctx.turn >= turn"), encoding="utf-8")
    broken = build(old, work / "before")
    fixed = build(HERE, work / "after")

    env = work / "env"
    subprocess.run(["uv", "venv", "--python", sys.executable, env], check=True)
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    install: list[str | Path] = ["uv", "pip", "install", "--python", python]
    subprocess.run([*install, sdk, redactor, broken], check=True)
    before = versions(python)
    tests: list[str | Path] = [python, "-I", "-m", "unittest", "discover", "-s", HERE / "tests"]
    failure = subprocess.run(tests, capture_output=True, text=True)
    if failure.returncode != 1 or "The note repeated on turn three." not in failure.stderr:
        raise SystemExit(f"Could not reproduce the reported failure.\n{failure.stderr}")
    print("Reproduced the extra note on turn three in 1.0.0.", flush=True)

    subprocess.run([*install, "--no-index", fixed], check=True)
    subprocess.run(["uv", "pip", "check", "--python", python], check=True)
    after = versions(python)
    if before[PACKAGE] != "1.0.0" or after != {**before, PACKAGE: "1.0.1.post1"}:
        raise SystemExit(
            "Expected only agents-example-turn-note to change from 1.0.0 to 1.0.1.post1."
        )
    subprocess.run(tests, check=True)
    print(f"Verified {PACKAGE} 1.0.1.post1. Kept {REDACTOR} {after[REDACTOR]}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sdk_wheel", type=Path)
    parser.add_argument("redactor_wheel", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        run(Path(directory), args.sdk_wheel, args.redactor_wheel)
