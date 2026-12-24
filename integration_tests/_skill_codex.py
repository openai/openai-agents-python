"""Run one native Codex version against an isolated, synthetic desk per request."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import UUID

from . import _skill_service
from ._skill_eval import Case, service_catalog
from ._skill_workflows import Workflow, catalog_for

VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*)?")


def _tool_env() -> dict[str, str]:
    # npm can use the operator's registry settings, but never receives the API key.
    return {
        k: os.environ[k]
        for k in (
            "HOME",
            "PATH",
            "TMPDIR",
            "LANG",
            "NODE_EXTRA_CA_CERTS",
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "NO_PROXY",
            "https_proxy",
            "http_proxy",
            "no_proxy",
        )
        if k in os.environ
    }


def install(directory: Path, requested: str) -> tuple[Path, str]:
    """Resolve latest once and verify the actual executable before any paid trial."""
    if requested != "latest" and not VERSION.fullmatch(requested):
        raise ValueError("Specify latest or an exact Codex version such as 0.179.0.")

    def run(*args: str) -> str:
        env = _tool_env()
        if args[0] == "npm":
            # Resolve config paths before switching npm to the temporary installation directory.
            for key, value in os.environ.items():
                if key.lower() == "npm_config_registry":
                    env[key] = value
                elif key.lower() in ("npm_config_userconfig", "npm_config_globalconfig") and value:
                    env[key] = str(Path(value).expanduser().absolute())
        else:
            env.update(HOME=str(directory), CODEX_HOME=str(directory))
        result = subprocess.run(
            args,
            cwd=directory,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(
                "Codex installation or version check failed. Check npm and the CLI version."
            )
        return result.stdout.strip()

    version = requested
    if requested == "latest":
        version = run(
            "npm",
            "view",
            "@openai/codex@latest",
            "version",
            "--prefer-online",
            "--cache",
            str(directory / "metadata"),
        )
        if not VERSION.fullmatch(version):
            raise RuntimeError("Could not resolve the latest Codex version.")
    run(
        "npm",
        "install",
        "--prefix",
        str(directory),
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        "--no-package-lock",
        "--include=optional",
        f"@openai/codex@{version}",
    )
    binary = directory / "node_modules" / ".bin" / "codex"
    if run(str(binary), "--version") != f"codex-cli {version}":
        raise RuntimeError("The installed Codex version differs from the requested version.")
    help_text = run(str(binary), "exec", "--help")
    features = run(str(binary), "features", "list")
    if not re.search(r"(?m)^multi_agent\s", features):
        raise RuntimeError("This Codex release lacks the required agent controls.")
    if not all(
        flag in help_text for flag in ("--ephemeral", "--strict-config", "--disable", "--json")
    ):
        raise RuntimeError("This version lacks required Codex exec isolation or event options.")
    return binary, version


def _workspace(root: Path, panel: int | None = None) -> Path:
    home = root / "home"
    config = home / ".codex"
    config.mkdir(parents=True)
    desk = root / "desk"
    desk.mkdir()
    rules = _skill_service.INSTRUCTIONS if panel is None else _skill_service.DESK_RULES
    documents = service_catalog()[0] if panel is None else catalog_for(panel)
    (desk / "AGENTS.md").write_text(rules + "\n", encoding="utf-8")
    for name, doc in documents.items():
        directory = desk / ".agents" / "skills" / name.replace(":", "-")
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {json.dumps(name)}\ndescription: {json.dumps(doc.description)}"
            f"\n---\n{doc.markdown}\n",
            encoding="utf-8",
        )
    # Keep service arguments and the simulated action ledger outside the shell's workspace.
    args = ["-I", str(Path(_skill_service.__file__).resolve()), str(root / "actions")]
    if panel is not None:
        args.append(str(panel))
    policy = f"""approval_policy = "never"
default_permissions = "evaluation"
web_search = "disabled"
[permissions.evaluation.filesystem]
":minimal" = "read"
[permissions.evaluation.filesystem.":workspace_roots"]
"." = "read"
[permissions.evaluation.network]
enabled = false
[shell_environment_policy]
inherit = "none"
[shell_environment_policy.set]
PATH = "/usr/bin:/bin"
HOME = {json.dumps(str(home))}
[analytics]
enabled = false
[mcp_servers.desk]
command = {json.dumps(sys.executable)}
args = {json.dumps(args)}
required = true
"""
    (config / "config.toml").write_text(policy, encoding="utf-8")
    return desk


def score(case: Case, stream: str, actions: list[str]) -> dict[str, Any]:
    """Score the final message and actual service calls. File reads are only observations."""
    reply, seen, _, metrics = _events(stream, None)
    correct = actions == ([case.route] if case.route else [])
    return dict(
        **metrics,
        outcome=reply == case.answer and correct,
        correct_actions=correct,
        target_seen=case.target in seen,
        bodies_seen=len(seen),
    )


def _events(stream: str, panel: int | None) -> tuple[str, set[str], str | None, dict[str, Any]]:
    documents = service_catalog()[0] if panel is None else catalog_for(panel)
    thread = None
    seen = set()
    reply = None
    usage = None
    for line in stream.splitlines():
        event = json.loads(line)
        if event["type"] == "thread.started" and panel is not None:
            thread = str(UUID(event["thread_id"]))
        elif event["type"] == "turn.completed":
            usage = event.get("usage") or {}
        elif event["type"] == "turn.failed":
            raise ValueError("Codex turn failed.")
        elif event["type"] == "item.completed":
            item = event["item"]
            if item["type"] == "agent_message":
                reply = item["text"].strip()
            elif item["type"] == "command_execution" and item.get("exit_code") == 0:
                seen.update(
                    k
                    for k, d in documents.items()
                    if d.markdown in item.get("aggregated_output", "")
                )
    if usage is None or reply is None:
        raise ValueError("Incomplete Codex event stream.")
    tokens: list[Any] = [
        usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")
    ]
    complete = (
        all(type(v) is int and v >= 0 for v in tokens)
        and 0 < tokens[0]
        and tokens[1] <= tokens[0]
        and tokens[2] > 0
    )
    return (
        reply,
        seen,
        thread,
        {
            "usage_complete": complete,
            "input_tokens": tokens[0] if complete else 0,
            "cached_tokens": tokens[1] if complete else 0,
            "output_tokens": tokens[2] if complete else 0,
        },
    )


async def _execute(command: list[str], desk: Path, env: dict[str, str], prompt: str) -> str:
    # Acquire the process group without a cancellation point before its cleanup handler.
    with subprocess.Popen(  # noqa: ASYNC220
        command,
        cwd=desk,
        env=env,
        start_new_session=True,
        encoding="utf-8",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        # Keep the child and all future launches under the cancellable worker's ownership.
        communication = asyncio.create_task(
            asyncio.to_thread(proc.communicate, prompt, timeout=120)
        )
        try:
            stream, _ = await asyncio.shield(communication)
        except BaseException:
            # The npm launcher can own both the native process and the local MCP service.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                # The entire process group may have exited before we could signal it.
                pass
            await asyncio.gather(communication, return_exceptions=True)
            raise
        if proc.returncode:
            raise RuntimeError("Codex execution failed.")
    return stream


async def invoke(binary: Path, model: str, case: Case | Workflow) -> dict[str, Any]:
    if os.environ.get("OPENAI_API_KEY_SOURCE") != "service-account":
        raise RuntimeError("A service account is required.")
    with tempfile.TemporaryDirectory(prefix="skill-trial-") as tmp:
        root = await asyncio.to_thread(Path(tmp).resolve)
        panel = case.panel if isinstance(case, Workflow) else None
        desk = _workspace(root, panel)
        env = {
            "HOME": str(root / "home"),
            "CODEX_HOME": str(root / "home" / ".codex"),
            "TMPDIR": str(root),
            "PATH": os.environ["PATH"],
            "SHELL": "/bin/sh",
            "LANG": "en_US.UTF-8",
            "CODEX_API_KEY": os.environ["OPENAI_API_KEY"],
        }
        command = [
            str(binary),
            "exec",
            "--strict-config",
            "--skip-git-repo-check",
            "--disable",
            "multi_agent",
            "--disable",
            "multi_agent_v2",
            "--json",
            "--disable",
            "apps",
            "-m",
            model,
        ]
        started = time.monotonic()
        ledger = root / "actions"
        prompts = (
            [step.prompt for step in case.steps] if isinstance(case, Workflow) else [case.prompt]
        )
        thread = None
        offset = 0
        turns = []
        usage_complete = True
        previous = (0, 0, 0)
        seen: set[str] = set()
        for i, prompt in enumerate(prompts):
            if len(prompts) == 1:
                args = [*command, "--ephemeral", "-"]
            elif i == 0:
                args = [*command, "-"]
            else:
                if not thread:
                    raise ValueError("No resumable Codex thread.")
                args = [*command, "resume", thread, "-"]
            stream = await _execute(args, desk, env, prompt)
            ledger_rows = ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else []
            actions = ledger_rows[offset:]
            offset = len(ledger_rows)
            if isinstance(case, Case):
                return {
                    **score(case, stream, actions),
                    "seconds": round(time.monotonic() - started, 3),
                }
            reply, observed, current, metrics = _events(stream, panel)
            if len(prompts) > 1 and (not current or i and current != thread):
                raise ValueError("Unexpected Codex thread.")
            thread = current
            seen.update(observed)
            step = case.steps[i]
            # Codex reports cumulative thread usage on resume, including prior requests.
            totals = (
                metrics["input_tokens"] - metrics["cached_tokens"],
                metrics["cached_tokens"],
                metrics["output_tokens"],
            )
            usage_complete &= (
                metrics["usage_complete"]
                and totals[2] > previous[2]
                and all(new >= old for new, old in zip(totals, previous, strict=True))
            )
            previous = totals
            turns.append(
                {
                    "outcome": step.matches(reply, actions),
                    "correct_actions": actions == [a for a, _ in step.actions],
                    "target_seen": bool(step.skills) and set(step.skills) <= seen,
                }
            )
        return {
            "outcome": all(t["outcome"] for t in turns),
            "turns": turns,
            "target_seen": all(t["target_seen"] for t in turns),
            "bodies_seen": len(seen),
            "input_tokens": metrics["input_tokens"],
            "cached_tokens": metrics["cached_tokens"],
            "output_tokens": metrics["output_tokens"],
            "usage_complete": usage_complete,
            "seconds": round(time.monotonic() - started, 3),
        }
