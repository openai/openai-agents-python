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
REPO_URL = "https://github.com/openai/openai-agents-python"
RELEASE = "alpha.3"
NATIVE_GUIDE = f"{REPO_URL}/blob/v1-alpha/native/codex/README.md"
EXAMPLES = f"{REPO_URL}/blob/v1-alpha/examples/codex"

# Public modules in v1.0.0-alpha.3, with a guide link where we have an example.
# New modules can appear in search before they appear in the navigation.
RELEASE_MODULES = {
    "__init__": None,
    "agent": "[Run a history tutor](../../quickstart.md#5-run-the-tutor) "
    "with [`Agent`](#openai_agents.codex.agent.Agent). In alpha.3, the Codex `Agent` "
    "does not accept `base_instructions` and has no `as_tool()` method.",
    "tool": "[Add an order lookup](../../tools.md#add-an-order-lookup) "
    "with [`function_tool`](#openai_agents.codex.tool.function_tool). "
    "Alpha.3 doesn't accept `input_transform`, `output_transform`, or `policy_timeout`.",
    "approvals": "[Approve or deny an order lookup](../../tools.md#approve-or-deny-a-call).",
    "result": "[Validate a JSON answer](../../results.md#read-a-year-from-json) "
    "from [`RunResult`](#openai_agents.codex.result.RunResult).",
    "items": "[Check the last assistant message](../../results.md#read-a-year-from-json).",
    "stream": "[Display text as it arrives](../../streaming.md#display-text-as-it-arrives).",
    "events": "[Display streaming text](../../streaming.md#display-text-as-it-arrives). "
    "In alpha.3, `RunRetrying` has no `details`, `http_status_code`, or `retryable`.",
    "usage": "[Read token usage after streaming](../../streaming.md#display-text-as-it-arrives).",
    "session": "[Keep a session open for follow-up questions](../../sessions.md).",
    "store": "[Choose how to save a session](../../sessions.md#choose-how-to-continue-later).",
    "sqlite": "[Save and reopen a conversation](../../sessions.md#reopen-a-session-with-sqlite).",
    "environment": "[Investigate a failing test](../../runtime.md#investigate-a-failing-test).",
    "errors": "[Handle a failed turn](../../runtime.md#when-a-turn-fails). "
    "In alpha.3, `RunError` has no `state`, `http_status_code`, or `retryable`.",
    "extensions/modal": f"[Fix a shipping bug on Modal]({EXAMPLES}/modal_single_turn.py).",
    "hooks": "[Run command hooks on the executor]"
    f"({NATIVE_GUIDE}#run-command-hooks-on-the-executor).",
    "postgres": f"[Store conversations in PostgreSQL]({NATIVE_GUIDE}#store-sessions-in-postgres).",
    "sandbox/gateway": "[Connect through an outbound gateway]"
    f"({NATIVE_GUIDE}#connect-through-an-outbound-gateway).",
    "engine": "To see the embedded runtime version without opening a session, "
    "call `codex_version()` from `openai_agents.codex` or run the "
    "[offline installation check](../../quickstart.md#3-check-the-installation).",
    "version": "Import the SDK version with `from openai_agents import __version__`. "
    "The alpha.3 wheel and a newer source build can both report `1.0.0a3`. "
    "Check whether you can import the feature you need. "
    "The [offline installation check](../../quickstart.md#3-check-the-installation) "
    "prints the Codex runtime version.",
}

DEVELOPMENT_EXAMPLES = {
    "extensions/json_output": "[Try JSON Schema validation offline]"
    "(../../../results.md#try-json-validation-offline).",
    "extensions/output": "[Check a streamed answer offline]"
    "(../../../results.md#try-json-validation-offline).",
    "extensions/a2a": "[Call an approved A2A agent]"
    f"({EXAMPLES}/tool_access.md#dispatch-to-an-approved-a2a-agent).",
    "extensions/mcp": "[Expose selected MCP tools]"
    f"({EXAMPLES}/tool_access.md#expose-selected-mcp-tools).",
    "extensions/project_instructions": "[Load project instructions]"
    f"({EXAMPLES}/tool_access.md#load-explicit-project-guidance).",
    "extensions/redis": "Pass a `RedisSessionStorage` instance as `storage=` to "
    "[reopen a session by ID](../../../sessions.md#reopen-a-session-with-sqlite) "
    "as in the SQLite example. Close the Redis client with `await client.aclose()` "
    "when you finish using it.",
    "extensions/store_filter": "Your async transform must return a `ConversationState` "
    "to save the snapshot or raise an exception to reject it. Returning `None` raises "
    "`TypeError`. To skip a write and preserve the existing snapshot, "
    "set `record.state = None` inside the store lock.",
    "extensions/tracing": "[Trace a reviewed result offline]"
    f"({EXAMPLES}/README.md#trace-a-reviewed-result-offline).",
    "testing": "[Test a session offline]"
    f"({EXAMPLES}/README.md#keep-a-session-with-one-owner-offline).",
}


def reference_page(relative: Path) -> str:
    name = relative.with_suffix("").as_posix()
    module = "openai_agents.codex"
    if name != "__init__":
        module += "." + name.replace("/", ".")
    # Material uses the navigation label as the H1. Keep the original heading links.
    anchor = "codex" if name == "__init__" else relative.stem.replace("_", "-")
    path = f"src/openai_agents/codex/{relative.as_posix()}"
    label = f"`{module}`"
    if "/" in name:
        # Let long import paths wrap before the module name on phones.
        package, leaf = module.rsplit(".", 1)
        label = f"<code>{package}.<wbr>{leaf}</code>"
    source = f"[{label}]({REPO_URL}/blob/v1-alpha/{path})"
    page = f'<a id="{anchor}"></a>\n\n'
    if name in RELEASE_MODULES:
        example = RELEASE_MODULES[name]
        page += (
            f"> This reference follows {source} on `v1-alpha`. "
            f"Check the [{RELEASE} source]({REPO_URL}/blob/v1.0.0-{RELEASE}/{path}) "
            "for released APIs.\n\n"
        )
    else:
        example = DEVELOPMENT_EXAMPLES.get(name)
        page += (
            f"> {RELEASE.capitalize()} does not include {source}. "
            f"On Linux x86-64, [build `v1-alpha` from source]"
            f"({NATIVE_GUIDE}#build-from-source).\n\n"
        )
    if example:
        page += example + "\n\n"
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
    elif name == "tool":
        # Distinguish the module from the decorator alias also named tool.
        page += "    options:\n      toc_label: Tool module\n"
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
