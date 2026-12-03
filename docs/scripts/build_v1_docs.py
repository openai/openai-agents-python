"""Build curated v1 guides and static API references without importing native code."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
REPO_URL = "https://github.com/openai/openai-agents-python"


def reference_page(relative: Path) -> str:
    name = relative.with_suffix("").as_posix()
    module = "openai_agents.codex"
    if name != "__init__":
        module += "." + name.replace("/", ".")
    # Material uses the navigation label as the H1. Keep the original heading links.
    anchor = "codex" if name == "__init__" else relative.stem.replace("_", "-")
    source = f"{REPO_URL}/blob/v1-alpha/src/openai_agents/codex/{relative.as_posix()}"
    page = (
        f'<a id="{anchor}"></a>\n\n'
        f"> View [`{module}`]({source}) on `v1-alpha`. "
        f"Some APIs are unavailable in [alpha.3]({REPO_URL}/releases/tag/v1.0.0-alpha.3).\n\n"
    )
    if name == "__init__":
        page += (
            "Choose a topic for field types and method signatures.\n\n"
            "- Configure an [agent](agent.md) and read its [results](result.md), "
            "[events](events.md), and [usage](usage.md).\n"
            "- Add [tools](tool.md), check [approvals](approvals.md), "
            "and choose an [environment](environment.md).\n"
            "- Open a [session](session.md) and choose [storage](store.md).\n\n"
        )
    page += f"::: {module}\n"
    # Keep the package overview short and the gateway CLI out of the Python API.
    if name in {"__init__", "sandbox/gateway"}:
        page += "    options:\n      show_if_no_docstring: false\n"
    elif name == "version":
        page += "    options:\n      members: [__version__]\n"
    elif name == "testing":
        page += '    options:\n      filters: ["!^_", "!^JsonObject$"]\n'
    elif name in {"approvals", "events", "items", "result", "usage"}:
        # Keep the field name and type together on data classes.
        page += "    options:\n      separate_signature: false\n"
    elif name == "environment":
        page += (
            "\nImport `Sandbox` and `local_sandbox` from `openai_agents.codex`.\n"
            "\n::: openai_agents.codex.sandbox\n"
            "    options:\n      members: [Sandbox, local_sandbox]\n"
        )
    return page


def prepare(destination: Path) -> None:
    package = ROOT / "src/openai_agents/codex"
    if not (package / "agent.py").is_file():
        raise SystemExit(f"Current checkout must contain v1 source at {package / 'agent.py'}")
    shutil.copytree(ROOT / "docs/v1", destination)
    for asset in ("assets", "stylesheets"):
        shutil.copytree(ROOT / "docs" / asset, destination / asset)
    reference = destination / "ref/codex"
    reference.mkdir(parents=True, exist_ok=True)
    (reference / "index.md").write_text(reference_page(Path("__init__.py")), encoding="utf-8")
    for module in sorted(package.rglob("*.py")):
        relative = module.relative_to(package)
        if any(part.startswith("_") for part in relative.parts):
            continue
        target = reference / relative.with_suffix(".md")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(reference_page(relative), encoding="utf-8")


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
