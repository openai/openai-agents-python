"""Build curated v1 guides and static API references without importing native code."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
REFERENCE_NOTE = (
    "> This reference follows the [`v1-alpha` development branch]"
    "(https://github.com/openai/openai-agents-python/tree/v1-alpha). "
    "Some APIs are unavailable in the [alpha.3 release]"
    "(https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.3)."
)


def prepare(destination: Path) -> None:
    package = ROOT / "src/openai_agents/codex"
    if not (package / "agent.py").is_file():
        raise SystemExit(f"Current checkout must contain v1 source at {package / 'agent.py'}")
    shutil.copytree(ROOT / "docs/v1", destination)
    for asset in ("assets", "stylesheets"):
        shutil.copytree(ROOT / "docs" / asset, destination / asset)
    reference = destination / "ref/codex"
    reference.mkdir(parents=True, exist_ok=True)
    (reference / "index.md").write_text(
        f"# Codex\n\n{REFERENCE_NOTE}\n\n::: openai_agents.codex\n", encoding="utf-8"
    )
    for module in sorted(package.rglob("*.py")):
        relative = module.relative_to(package)
        if any(part.startswith("_") for part in relative.parts):
            continue
        target = reference / relative.with_suffix(".md")
        target.parent.mkdir(parents=True, exist_ok=True)
        identifier = ".".join(("openai_agents", "codex", *relative.with_suffix("").parts))
        target.write_text(
            f"# {module.stem.replace('_', ' ').title()}\n\n{REFERENCE_NOTE}\n\n::: {identifier}\n",
            encoding="utf-8",
        )


def main() -> None:
    with TemporaryDirectory(prefix="agents-v1-docs-") as temp:
        docs = Path(temp) / "docs"
        prepare(docs)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "mkdocs",
                "build",
                "--config-file",
                str(ROOT / "docs/mkdocs.v1.yml"),
            ],
            cwd=ROOT,
            env={**os.environ, "V1_DOCS_SRC": str(ROOT / "src"), "V1_DOCS_DIR": str(docs)},
            check=True,
        )


if __name__ == "__main__":
    main()
