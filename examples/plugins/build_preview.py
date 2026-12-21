"""Build the private plugin SDK wheel without changing the SDK's release metadata."""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]


def build(out: Path) -> None:
    # The release checkout and the published SDK share a version. Give installers
    # a distinct candidate without maintaining a second set of SDK dependencies.
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    baseline = 'version = "0.28.0"'
    if project.count(baseline) != 1:
        raise SystemExit("SDK version changed. Review the preview version and plugin dependencies.")

    with TemporaryDirectory() as directory:
        stage = Path(directory)
        for name in ("README.md", "LICENSE", ".gitignore"):
            shutil.copyfile(ROOT / name, stage / name)
        shutil.copytree(
            ROOT / "src" / "agents",
            stage / "src" / "agents",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        (stage / "pyproject.toml").write_text(
            project.replace(baseline, 'version = "0.28.1.dev1"'), encoding="utf-8"
        )
        subprocess.run(["uv", "build", "--wheel", stage, "--out-dir", out.resolve()], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, required=True)
    build(parser.parse_args().out_dir)
