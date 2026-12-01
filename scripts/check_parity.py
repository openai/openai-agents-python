"""Compare two Responses requests from the private Session and codex exec on loopback.

Run with Python 3.11+ in the native wheel environment. Pass the path to the
matching Codex CLI. Install the wheel outside writable roots (including /tmp)
so its protected helper directory does not change the workspace permission profile.
A different CLI release or a body difference fails the check.
"""

import argparse
import asyncio
import difflib
import json
import os
import re
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import tomllib

SKILL = ".agents/skills/parity-probe/SKILL.md"
DESCRIPTION = "Read the workspace parity probe and report its contents."
MARKER = "The probe contains a silver maple."
PROMPT = "Read the parity-probe skill file and tell me what it contains."
TIMEOUT = 45

# Give both clients the same non-interactive workspace and tool settings.
PROFILE = (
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


def normalize(bodies, root):
    """Normalize only generated values at their known wire locations."""
    ids = {}
    uuid = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")

    def label(match):
        return ids.setdefault(match[0], f"<id-{len(ids) + 1}>")

    def metadata(fields):
        for key in sorted(fields):
            value = fields[key]
            if key in ("create_time", "turn_started_at_unix_ms") and isinstance(
                value, (int, float)
            ):
                fields[key] = "<time>"
            elif (key in ("id", "prompt_cache_key") or key.endswith(("_id", "-id"))) and isinstance(
                value, str
            ):
                fields[key] = uuid.sub(label, value)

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
                        part["text"] = re.sub(
                            re.escape(str(root)) + r"/\.tmp[\w-]+/skills/",
                            str(root / "skills") + "/",
                            part["text"],
                        )
            if item.get("type") == "function_call_output" and item.get("call_id") == "call_probe":
                item["output"] = re.sub(
                    r"^Chunk ID: [0-9a-f]+\nWall time: [0-9.]+ seconds\n",
                    "Chunk ID: <chunk>\nWall time: <time> seconds\n",
                    item["output"],
                )
            if (
                item.get("type") == "custom_tool_call_output"
                and item.get("call_id") == "call_probe"
            ):
                for part in item["output"]:
                    if "text" in part:
                        part["text"] = re.sub(
                            r"^Script completed\nWall time [0-9.]+ seconds\n",
                            "Script completed\nWall time <time> seconds\n",
                            part["text"],
                        )
    return json.dumps(bodies, indent=2, ensure_ascii=False, sort_keys=True).splitlines(
        keepends=True
    )


async def run_sdk(workspace):
    from agents import Agent
    from agents.models._codex_session import Session
    from agents.models.codex import CodexProvider

    provider = CodexProvider(cwd=workspace, config_overrides=PROFILE)
    try:
        async with Session(
            Agent(name="Probe"),
            provider,
            environment={"workspace": str(workspace)},
            approval_policy="never",
            subagents=False,
        ) as session:
            result = await session.run(PROMPT)
            return result.final_output
    finally:
        await provider.aclose()


def capture(root, cli, mode, output_dir=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            if self.path != "/v1/responses" or len(requests) >= 2:
                self.send_error(400)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            if len(requests) == 1 and mode == "code_mode_only":
                args = json.dumps({"cmd": f"cat {SKILL}"})
                item = {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "call_probe",
                    "input": f"text((await tools.exec_command({args})).output)",
                }
            elif len(requests) == 1:
                item = {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "call_probe",
                    "arguments": json.dumps({"cmd": f"cat {SKILL}"}),
                }
                for tool in body["tools"]:
                    if tool["type"] == "namespace" and any(
                        t.get("name") == "exec_command" for t in tool["tools"]
                    ):
                        item["namespace"] = tool["name"]
            else:
                item = {
                    "type": "message",
                    "role": "assistant",
                    "id": "answer",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": MARKER}],
                }
            response = {"id": f"response-{len(requests)}"}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in (
                {"type": "response.created", "response": response},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": response},
            ):
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

    workspace = root / "workspace"
    probe = workspace / SKILL
    probe.parent.mkdir(parents=True)
    probe.write_text(
        f"---\nname: parity-probe\ndescription: {DESCRIPTION}\n---\n{MARKER}\n", encoding="utf-8"
    )
    home = root / ".codex"
    home.mkdir()
    catalog = home / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "probe",
                        "display_name": "Probe",
                        "base_instructions": "Use the available local tools.",
                        "shell_type": "unified_exec",
                        "apply_patch_tool_type": "freeform",
                        "tool_mode": mode,
                        "supported_reasoning_levels": [],
                        "visibility": "list",
                        "supported_in_api": True,
                        "support_verbosity": False,
                        "experimental_supported_tools": [],
                        "priority": 0,
                        "truncation_policy": {"mode": "tokens", "limit": 10000},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        (home / "config.toml").write_text(
            f"""model = "probe"
model_catalog_json = {json.dumps(str(catalog))}
model_provider = "fixture"
check_for_update_on_startup = false
[features]
code_mode = {str(mode == "code_mode_only").lower()}
[model_providers.fixture]
name = "Loopback"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
""",
            encoding="utf-8",
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            if cli is None:
                answer = asyncio.run(asyncio.wait_for(run_sdk(workspace), TIMEOUT))
            else:
                answer = subprocess.check_output(
                    [
                        cli,
                        "exec",
                        "--ephemeral",
                        "--skip-git-repo-check",
                        *(arg for setting in PROFILE for arg in ("-c", setting)),
                        "-",
                    ],
                    cwd=workspace,
                    input=PROMPT,
                    text=True,
                    timeout=TIMEOUT,
                ).strip()
        finally:
            server.shutdown()
            thread.join()
    if answer != MARKER or len(requests) != 2:
        raise RuntimeError(
            f"Expected the probe answer and two requests, got {answer!r} "
            f"and {len(requests)} requests"
        )
    if not any(
        DESCRIPTION in part.get("text", "")
        for item in requests[0]["input"]
        if item.get("role") == "developer"
        for part in item.get("content", [])
    ):
        raise RuntimeError("The first request omitted the workspace skill")
    outputs = [
        item["output"]
        for item in requests[1]["input"]
        if item.get("type") in ("function_call_output", "custom_tool_call_output")
        and item.get("call_id") == "call_probe"
    ]
    if len(outputs) != 1 or MARKER not in str(outputs[0]):
        raise RuntimeError(f"The second request did not contain the skill read: {outputs!r}")
    if output_dir is not None:
        client = "cli" if cli is not None else "session"
        (output_dir / f"{mode}-{client}.json").write_text(
            json.dumps(requests, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return normalize(requests, root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("--mode", choices=("direct", "code_mode_only"))
    parser.add_argument("--output-dir", type=Path, help="Save unmodified request bodies privately.")
    args = parser.parse_args()
    if args.output_dir is not None:
        args.output_dir = args.output_dir.resolve()
        args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cli = args.cli.resolve(strict=True)
    lock = Path(__file__).resolve().parents[1] / "native/codex/Cargo.lock"
    core = next(
        p
        for p in tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
        if p["name"] == "codex-core"
    )
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve() / "run"
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "CODEX_HOME": str(root / ".codex"),
            "TMPDIR": temp,
            "USERPROFILE": str(root),
            "NO_PROXY": "127.0.0.1,localhost",
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
            "OPENAI_API_KEY": "synthetic-parity-key",
            "OPENAI_BASE_URL": "http://127.0.0.1:1/v1",
        }
        with patch.dict(os.environ, env, clear=True):
            from agents.models import _codex_native

            if _codex_native.CODEX_REVISION != core["source"].split("#")[-1]:
                raise RuntimeError(
                    "The installed native extension does not match the checkout's Core pin"
                )
            actual = subprocess.check_output([cli, "--version"], text=True, timeout=TIMEOUT).strip()
            expected = f"codex-cli {core['version']}"
            matched = actual == expected
            if not matched:
                print(
                    f"Version mismatch: expected {expected}, got {actual}. "
                    "Comparing for diagnostics only."
                )
            for mode in [args.mode] if args.mode else ["direct", "code_mode_only"]:
                sdk = capture(root, None, mode, args.output_dir)
                root.rename(root.with_name(f"{mode}-sdk"))
                reference = capture(root, cli, mode, args.output_dir)
                root.rename(root.with_name(f"{mode}-cli"))
                diff = list(
                    difflib.unified_diff(
                        reference, sdk, fromfile=f"{mode}/codex exec", tofile=f"{mode}/Session"
                    )
                )
                if diff:
                    print("".join(diff))
                    matched = False
                else:
                    print(f"{mode}: matched both requests, including the skill and shell result.")
    return 0 if matched else 1


if __name__ == "__main__":
    raise SystemExit(main())
