"""Compare the SDK's Responses requests with those from the pinned codex exec."""

import argparse
import asyncio
import copy
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from codex_cli_bin import bundled_codex_path

from openai_agents.codex import Agent, codex_version
from openai_agents.codex.testing import JsonObject, MockModel, mock_responses

# Capture caller configuration before mock_responses isolates the environment.
MODELS = (os.environ.get("OPENAI_MODEL", ""), os.environ.get("OPENAI_CODE_MODE_MODEL", ""))
SKILL = ".agents/skills/parity-probe/SKILL.md"
DESCRIPTION = "Read the workspace parity probe and report its contents."
MARKER = "The probe contains a silver maple."
PROMPT = "Read the parity-probe skill file and tell me what it contains."
TIMEOUT = 30

# Match the SDK's single-thread, non-interactive settings. Let exec assemble its
# own extension registry, model instructions, tool schemas and input items.
EXEC_PROFILE = (
    'default_permissions=":workspace"',
    'approval_policy="never"',
    "allow_login_shell=false",
    'shell_environment_policy.inherit="core"',
    'web_search="disabled"',
    "tools.experimental_request_user_input.enabled=false",
    "features.multi_agent=false",
    "features.multi_agent_v2=false",
    "features.goals=false",
    "features.memories=false",
    "features.shell_snapshot=false",
    "features.plugins=false",
    "features.apps=false",
    "features.hooks=false",
)


def script(model: MockModel, name: str) -> None:
    command = {"cmd": f"cat {SKILL}"}
    if name == MODELS[1]:
        model.respond(
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "call_probe",
                "input": f"text((await tools.exec_command({json.dumps(command)})).output)",
            }
        )
    else:
        model.call("exec_command", command, call_id="call_probe")
    model.reply(MARKER)


def codex_exec(model: str, prompt: str, workspace: Path, defaults: bool) -> str:
    command = [
        str(bundled_codex_path()),
        "exec",
        "--ephemeral",
        "--skip-git-repo-check",
        "--ignore-user-config",
        "--model",
        model,
        "-c",
        f'openai_base_url="{os.environ["OPENAI_BASE_URL"]}"',
    ]
    if not defaults:
        for setting in EXEC_PROFILE:
            command.extend(["-c", setting])
    process = subprocess.run(
        [*command, "-"],
        input=prompt,
        capture_output=True,
        text=True,
        cwd=workspace,
        timeout=TIMEOUT,
    )
    if process.returncode:
        raise RuntimeError(f"codex exec exited with {process.returncode}\n{process.stderr}")
    return process.stdout.strip()


def capture(root: Path, client: str, model: str, prompt: str, defaults: bool) -> list[JsonObject]:
    workspace = root / "workspace"
    probe = workspace / SKILL
    probe.parent.mkdir(parents=True)
    probe.write_text(
        f"---\nname: parity-probe\ndescription: {DESCRIPTION}\n---\n{MARKER}\n", encoding="utf-8"
    )
    with mock_responses(root) as mock:
        script(mock, model)
        if client == "sdk":
            run = Agent(model=model).run(prompt, workspace=workspace)
            answer = asyncio.run(asyncio.wait_for(run, TIMEOUT)).final_output
        else:
            answer = codex_exec(model, prompt, workspace, defaults)
        if answer != MARKER:
            raise RuntimeError(f"{client} returned an unexpected final answer: {answer!r}")
    return mock.requests


UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def normalize(requests: list[JsonObject], root: Path) -> list[JsonObject]:
    """Replace run-specific values only at the wire locations where Codex emits them."""
    ids: dict[str, str] = {}
    skill_root = re.compile(re.escape(str(root / "tmp")) + r"/\.tmp[\w-]+/skills/")

    def label(match: re.Match[str]) -> str:
        return ids.setdefault(match[0], f"<id-{len(ids) + 1}>")

    def metadata(fields: JsonObject) -> None:
        for key in sorted(fields):
            if key in ("create_time", "turn_started_at_unix_ms") and isinstance(
                fields[key], (int, float)
            ):
                fields[key] = "<time>"
            elif key in ("id", "prompt_cache_key") or key.endswith(("_id", "-id")):
                if isinstance(fields[key], str):
                    fields[key] = UUID.sub(label, fields[key])

    bodies = copy.deepcopy(requests)
    for body in bodies:
        metadata(body)
        client = body.get("client_metadata", {})
        metadata(client)
        if "x-codex-turn-metadata" in client:
            turn = json.loads(client["x-codex-turn-metadata"])
            metadata(turn)
            if turn.get("turn_trigger") == "exec":
                del turn["turn_trigger"]
            client["x-codex-turn-metadata"] = turn
        for item in body["input"]:
            metadata(item)
            metadata(item.get("internal_chat_message_metadata_passthrough", {}))
            if item.get("role") == "developer":
                for part in item.get("content", []):
                    if part.get("text", "").startswith("<skills_instructions>"):
                        part["text"] = skill_root.sub(
                            str(root / "user/.codex/skills") + "/", part["text"]
                        )
            if item.get("call_id") == "call_probe":
                if item["type"] == "function_call_output" and isinstance(item["output"], str):
                    item["output"] = re.sub(
                        r"^Chunk ID: [0-9a-f]+\nWall time: [0-9.]+ seconds\n",
                        "Chunk ID: <chunk>\nWall time: <time> seconds\n",
                        item["output"],
                    )
                if item["type"] == "custom_tool_call_output" and isinstance(item["output"], list):
                    for part in item["output"]:
                        if "text" in part:
                            part["text"] = re.sub(
                                r"^Script completed\nWall time [0-9.]+ seconds\n",
                                "Script completed\nWall time <time> seconds\n",
                                part["text"],
                            )
    return bodies


def formatted(requests: list[JsonObject]) -> str:
    return json.dumps(requests, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def check_probe(requests: list[JsonObject]) -> None:
    if len(requests) != 2:
        raise RuntimeError(f"expected two model requests, got {len(requests)}")
    if not any(
        DESCRIPTION in part.get("text", "")
        for item in requests[0]["input"]
        if item.get("role") == "developer"
        for part in item.get("content", [])
    ):
        raise RuntimeError("workspace skill missing from the initial developer message")
    outputs = [
        i["output"]
        for i in requests[1]["input"]
        if i.get("call_id") == "call_probe" and "output" in i
    ]
    if MARKER not in json.dumps(outputs):
        raise RuntimeError(f"sandbox could not read the probe skill: {outputs}")


def compare(model: str, args: argparse.Namespace) -> bool:
    captures = {}
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve() / "run"
        for client in ("sdk", "exec"):
            requests = capture(root, client, model, args.prompt, args.exec_defaults)
            # Recreate the same paths with fresh files for the other client.
            shutil.rmtree(root)
            if args.output_dir:
                path = args.output_dir / f"{model}-{client}.json"
                path.write_text(formatted(requests), encoding="utf-8")
            captures[client] = normalize(requests, root)
    # Split multiline prompts for a readable diff while retaining the escaped newline.
    reference, sdk = (formatted(captures[k]).replace(r"\n", "\\n\n") for k in ("exec", "sdk"))
    if reference != sdk:
        sys.stdout.writelines(
            difflib.unified_diff(
                reference.splitlines(keepends=True),
                sdk.splitlines(keepends=True),
                fromfile=f"{model}/codex exec",
                tofile=f"{model}/sdk",
            )
        )
        return False
    check_probe(captures["sdk"])
    print(f"{model} matched both requests, including the skill catalog and shell result.")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, help="run just one tool mode")
    parser.add_argument("--prompt", default=PROMPT)
    parser.add_argument(
        "--output-dir", type=Path, help="save the unmodified request bodies as JSON"
    )
    parser.add_argument(
        "--exec-defaults", action="store_true", help="use exec's own feature and sandbox defaults"
    )
    args = parser.parse_args()
    if any(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model) is None for model in MODELS):
        parser.error(
            "Set OPENAI_MODEL and OPENAI_CODE_MODE_MODEL to model IDs containing "
            "only letters, digits, dots, underscores or hyphens, starting with a letter or digit"
        )
    if MODELS[0] == MODELS[1]:
        parser.error("OPENAI_MODEL and OPENAI_CODE_MODE_MODEL must be distinct")
    try:
        version = codex_version()
        with TemporaryDirectory() as temp, mock_responses(Path(temp)):
            cli = subprocess.check_output(
                [str(bundled_codex_path()), "--version"], text=True, timeout=TIMEOUT
            )
        if cli.strip() != f"codex-cli {version}":
            raise RuntimeError(f"version mismatch: engine {version}, {cli.strip()}")
        if args.output_dir:
            args.output_dir.mkdir(parents=True, exist_ok=True)
        models = [args.model] if args.model else MODELS
        matches = [compare(model, args) for model in models]
        return 0 if all(matches) else 1
    except (
        AssertionError,
        RuntimeError,
        OSError,
        ValueError,
        asyncio.TimeoutError,
        subprocess.SubprocessError,
    ) as error:
        print(f"Parity check failed: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
