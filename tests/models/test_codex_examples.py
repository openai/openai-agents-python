"""Exercise public Runner examples against a loopback model and real workspace tools."""

import json
import os
import shutil
import subprocess
import sys
from contextlib import aclosing
from importlib.util import find_spec
from pathlib import Path

import pytest

from .test_codex_mutable_tool_hooks import (
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)

pytestmark = pytest.mark.skipif(
    sys.platform not in {"linux", "darwin"}, reason="Uses a Unix workspace."
)


def command(call_id, cmd, *, namespace=None):
    item = {
        "type": "function_call",
        "name": "exec_command",
        "call_id": call_id,
        "arguments": json.dumps({"cmd": cmd, "login": False}),
    }
    if namespace is not None:
        item["namespace"] = namespace
    return item


def configure(tmp_path, monkeypatch, port):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-example-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.toml").write_text(
        f"""model = "fixture"
model_provider = "fixture"
check_for_update_on_startup = false
approval_policy = "never"
default_permissions = "fixture"
[permissions.fixture.filesystem]
":root" = "read"
{json.dumps(str(tmp_path / "workspace"))} = "write"
[features]
plugins = false
hooks = false
code_mode = false
[model_providers.fixture]
name = "Loopback"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
""",
        encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("backend,repair", [("local", True), ("modal", True), ("local", False)])
async def test_shipping_example(tmp_path, monkeypatch, model_endpoint, backend, repair, capsys):
    if find_spec("agents.models._codex_native") is None:
        pytest.skip("Requires the embedded Codex extension.")
    from examples.codex import shipping_fix

    # Keep the real Runner, shell tools, and workspace. Only substitute remote provisioning.
    if backend == "modal":
        pytest.importorskip("modal")
        from agents.extensions import sandbox as extensions

        class LocalStandIn(shipping_fix.UnixLocalSandboxClient):
            async def create(self, *, manifest, options):
                return await super().create(manifest=manifest)

        monkeypatch.setattr(extensions, "ModalSandboxClient", LocalStandIn)

    port, requests, items = model_endpoint
    configure(tmp_path, monkeypatch, port)

    fix = "sed 's/> 5000/>= 5000/' shipping.py > fixed && mv fixed shipping.py"
    items.extend(
        [
            command("review", "python3 -B check_shipping.py", namespace="agents_sdk"),
            final_message(),
            command(
                "fix",
                (fix if repair else ": > check_shipping.py") + " && python3 -B check_shipping.py",
                namespace="agents_sdk",
            ),
            final_message(),
        ]
    )
    if repair:
        await shipping_fix.main(backend)
        assert "Verified shipping fees" in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="Shipping check failed"):
            await shipping_fix.main(backend)
    assert len(requests) == 4
    assert "Orders of exactly $50 should ship free" in json.dumps(requests[1]["input"])
    history = json.dumps(requests[2]["input"])
    assert "explain the failure" in history and "Fix the bug you found" in history


def test_remote_csv_across_workers(tmp_path, monkeypatch, model_endpoint, session_ids):
    """Keep the remote files and the conversation across a fresh Python process."""
    executor = shutil.which("codex-exec-server")
    if not executor or find_spec("agents.models._codex_native") is None:
        pytest.skip("Requires the embedded Codex extension and a local exec-server binary.")
    port, requests, items = model_endpoint
    configure(tmp_path, monkeypatch, port)
    started = tmp_path / "executor-starts"
    launch = [
        "-c",
        'echo started >> "$1"; shift; exec "$@"',
        "sh",
        str(started),
        executor,
        "--listen",
        "stdio",
    ]
    (tmp_path / "environments.toml").write_text(
        'default = "remote"\ninclude_local = false\n[[environments]]\nid = "remote"\n'
        f'program = "/bin/sh"\nargs = {json.dumps(launch)}\n',
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    orders = "order_id,item\nA12,tea\nB07,coffee\nA12,tea\nC18,tea\nB07,coffee\n"
    (workspace / "orders.csv").write_text(orders, encoding="utf-8")

    review = final_message()
    review["content"][0]["text"] = "A12 and B07 repeat."
    items.extend(
        [
            command("inspect", "cat orders.csv"),
            review,
            command("clean", "awk '!seen[$0]++' orders.csv > cleaned.csv"),
            final_message(),
        ]
    )

    # A subprocess ensures that neither the provider nor an in-memory session can carry the turn.
    def run_worker():
        return subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                "import asyncio, sys; from pathlib import Path; "
                "from tests.models.test_codex_examples import csv_worker; "
                "asyncio.run(csv_worker(Path(sys.argv[1])))",
                str(tmp_path),
            ],
            cwd=Path(__file__).resolve().parents[2],
            env={
                key: os.environ[key]
                for key in ("PATH", "HOME", "CODEX_HOME", "TMPDIR")
                if key in os.environ
            }
            | {
                "OPENAI_AGENTS_DISABLE_TRACING": "1",
                "OPENAI_API_KEY": "synthetic-csv-key",
                "OPENAI_BASE_URL": "http://127.0.0.1:1/v1",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "NO_PROXY": "127.0.0.1,localhost",
            },
            text=True,
            timeout=45,
        )

    assert "A12 and B07 repeat." in run_worker()
    assert (workspace / "orders.csv").read_text(encoding="utf-8") == orders
    assert not (workspace / "cleaned.csv").exists()
    first_starts = started.read_text(encoding="utf-8")
    assert "done" in run_worker()
    assert len(started.read_text(encoding="utf-8")) > len(first_starts)
    assert (workspace / "cleaned.csv").read_text(encoding="utf-8") == (
        "order_id,item\nA12,tea\nB07,coffee\nC18,tea\n"
    )
    assert len(requests) == 4
    inspected = [
        item["output"]
        for item in requests[1]["input"]
        if item.get("call_id") == "inspect" and "output" in item
    ]
    assert len(inspected) == 1 and orders in inspected[0]
    assert "A12 and B07 repeat." in json.dumps(requests[2]["input"])
    assert session_ids[0] and len(set(session_ids)) == 1


async def csv_worker(root):
    from agents import Agent, ResumableSession, RunConfig, Runner
    from agents.models.codex import CodexProvider
    from examples.codex.native_approval import SQLiteStore

    store = SQLiteStore(root / "history.db")
    saved = root / "session-id"
    agent = Agent(name="Orders")
    async with aclosing(CodexProvider(cwd=root / "workspace")) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        if not saved.exists():
            session = await ResumableSession.create(store)
            prompt = "Read orders.csv and list repeated IDs. Leave it unchanged."
            result = await Runner.run(agent, prompt, session=session, run_config=config)
            print(result.final_output)
            saved.write_text(session.session_id)
        else:
            session = await ResumableSession.resume(store, saved.read_text())
            prompt = "Deduplicate into cleaned.csv, keeping the first of each in order."
            stream = Runner.run_streamed(agent, prompt, session=session, run_config=config)
            async for event in stream.stream_events():
                if event.type == "raw_response_event":
                    if event.data.type == "response.output_text.delta":
                        print(event.data.delta, end="", flush=True)
