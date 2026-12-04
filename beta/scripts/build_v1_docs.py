"""Build curated v1 guides and static API references without importing native code."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]


def prepare(destination: Path) -> None:
    package = ROOT / "src/openai_agents/codex"
    if not (package / "agent.py").is_file():
        raise SystemExit(f"Current checkout must contain v1 source at {package / 'agent.py'}")
    shutil.copytree(ROOT / "docs/v1", destination)
    for asset in ("assets", "stylesheets"):
        shutil.copytree(ROOT / "docs" / asset, destination / asset)
    reference = destination / "ref/codex"
    for module in sorted(package.rglob("*.py")):
        relative = module.relative_to(package)
        if any(part.startswith("_") for part in relative.parts):
            continue
        target = reference / relative.with_suffix(".md")
        # The reference template supplies the directive for a new module.
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()


def package_imports() -> dict[str, set[str]]:
    """Read direct re-exports without importing the native SDK."""
    package = ROOT / "src/openai_agents/codex/__init__.py"
    imports: dict[str, set[str]] = {}
    for node in ast.parse(package.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.ImportFrom) and node.module:
            module = resolve_name("." * node.level + node.module, "openai_agents.codex")
            for name in node.names:
                if not name.asname:
                    imports.setdefault(name.name, set()).add(module)
    return imports


def label_api_search_results(index: Path) -> None:
    """Send searches for a symbol and its package alias to the same API page."""
    data = json.loads(index.read_text(encoding="utf-8"))
    imports = package_imports()
    aliases = set()
    for entry in data["docs"]:
        page, _, anchor = entry["location"].partition("#")
        if not page.startswith("ref/codex/") or not anchor.startswith("openai_agents.codex."):
            continue
        module = page.removeprefix("ref/codex/").replace("/", ".")
        symbol = anchor.removeprefix("openai_agents.codex.").removeprefix(module)
        if module == "environment.":
            symbol = symbol.removeprefix("sandbox.")
        entry["names"] = f"{anchor} {symbol.rsplit('.', 1)[-1]}"
        owner = symbol.partition(".")[0]
        if module and imports.get(owner) == {anchor.removesuffix(f".{symbol}")}:
            alias = f"openai_agents.codex.{symbol}"
            entry["names"] += f" {alias}"
            aliases.add(f"ref/codex/#{alias}")
        # Prefer classes over their fields, especially the two SDK entry points.
        if "." in symbol:
            entry["boost"] = 0.5
        elif module == "agent." and symbol in {"Agent", "Runner"}:
            entry["boost"] = 3

        # Move inline signatures into the excerpt and drop mkdocstrings badges.
        signature, end, _ = entry["title"].partition("</code>")
        if end and signature.startswith("<code>") and signature != f"<code>{symbol}":
            entry["text"] += f"<p>{signature}</code></p>"
        entry["title"] = symbol
    data["docs"] = [entry for entry in data["docs"] if entry["location"] not in aliases]
    index.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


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
        label_api_search_results(ROOT / ".tmp/v1-site/search/search_index.json")


if __name__ == "__main__":
    main()
