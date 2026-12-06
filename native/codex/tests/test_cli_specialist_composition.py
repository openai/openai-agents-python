"""Exercise the CLI tool through the alpha Agent dispatch path.

Only the native wire and subprocess transport are scripted. No CLI binary,
Classic Runner, model provider, credentials or live services are used.
"""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openai_agents.classic.extensions.experimental.codex import (
    CodexOptions,
    CodexToolOptions,
    ItemCompletedEvent,
    ThreadOptions,
    TurnOptions,
)
from openai_agents.codex import Agent, EngineError, ToolError

_example = Path(__file__).resolve().parents[3] / "examples/codex/cli_specialist.py"
_spec = importlib.util.spec_from_file_location("cli_specialist_recipe", _example)
assert _spec is not None and _spec.loader is not None
_recipe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_recipe)


class NativePeer:
    def __init__(self, arguments):
        self.arguments = arguments
        self.queue = asyncio.Queue()
        self.callback_result = None
        self.run_id = None

    def finish(self):
        self.queue.put_nowait(
            json.dumps(
                {
                    "id": self.run_id,
                    "result": {
                        "turn_id": "turn",
                        "final_output": "Parent completed",
                        "state": {"thread_id": "parent", "version": 1, "items": []},
                        "thread_usage": None,
                        "model_context_window": None,
                    },
                }
            )
        )

    def send(self, message):
        request = json.loads(message)
        if request.get("method") == "run":
            self.run_id = request["id"]
            self.queue.put_nowait(
                json.dumps({"method": "turn/started", "params": {"turn_id": "turn"}})
            )
            self.queue.put_nowait(
                json.dumps(
                    {
                        "id": "callback",
                        "method": "callback/request",
                        "params": {
                            "kind": "function_tool",
                            "thread_id": "parent",
                            "turn_id": "turn",
                            "call_id": "call",
                            "details": {"tool": "codex_specialist", "arguments": self.arguments},
                        },
                    }
                )
            )
        elif request.get("method") == "interrupt":
            self.finish()
        elif request.get("id") == "callback":
            self.callback_result = request["result"]
            self.finish()
        else:
            result = {"thread_id": "parent"} if request.get("method") == "open" else None
            if request.get("method") == "prepare":
                result = {"thread_id": "parent", "version": 1, "items": []}
            self.queue.put_nowait(json.dumps({"id": request["id"], "result": result}))

    async def receive(self):
        return await self.queue.get()

    async def close(self):
        pass


class FakeProcess:
    def __init__(self, events):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        for event in events:
            self.stdout.feed_data((json.dumps(event) + "\n").encode())
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.stdin = SimpleNamespace(write=lambda data: None, drain=self.drain, close=lambda: None)
        self.returncode = 0

    async def drain(self):
        pass

    async def wait(self):
        return self.returncode


@pytest.mark.parametrize(
    "case",
    [
        "resume",
        "thread_reuse",
        "persist",
        "image_allowed",
        "image_denied",
        "approval_denied",
        "no_approval",
        "unregistered",
    ],
)
def test_cli_specialist_public_dispatch(tmp_path, case):
    image = tmp_path / "synthetic-image"
    image.write_bytes(b"SYNTHETIC IMAGE")
    arguments = {
        "inputs": [{"type": "text", "text": "Inspect this turn"}],
        "thread_id": "resume-id",
    }
    if case in {"image_allowed", "image_denied", "approval_denied", "no_approval", "unregistered"}:
        arguments["inputs"].append({"type": "local_image", "path": "diagram"})
    if case in {"thread_reuse", "persist"}:
        arguments["thread_id"] = None
    peer = NativePeer(arguments)
    opened_images = []
    original_open = Path.open

    def watch_open(path, *args, **kwargs):
        if path == image:
            assert approvals, "Image read preceded application approval"
            assert case == "image_allowed", "Denied image was opened"
            opened_images.append(path)
        return original_open(path, *args, **kwargs)

    calls = []
    reads = []
    items = []
    streamed = []
    schemas = []
    approvals = []

    async def on_stream(event):
        await asyncio.sleep(0)
        streamed.append(event.event.type)
        if isinstance(event.event, ItemCompletedEvent):
            items.append(event.event.item)

    async def spawn(*command, **kwargs):
        calls.append((command, kwargs))
        if "--image" in command:
            path = Path(command[command.index("--image") + 1])
            reads.append(await asyncio.to_thread(path.read_bytes))
        schema_path = Path(command[command.index("--output-schema") + 1])
        schemas.append(json.loads(await asyncio.to_thread(schema_path.read_text)))
        return FakeProcess(
            [
                {"type": "thread.started", "thread_id": "resume-id"},
                {"type": "turn.started"},
                {
                    "type": "item.completed",
                    "item": {"type": "reasoning", "id": "reason", "text": "Synthetic reasoning"},
                },
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "id": "message", "text": '{"answer":"ok"}'},
                },
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 11, "cached_input_tokens": 3, "output_tokens": 5},
                },
            ]
        )

    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    tool = _recipe.cli_specialist(
        CodexToolOptions(
            name="codex_specialist",
            codex_options=CodexOptions(codex_path_override="/synthetic/codex", env={}),
            default_thread_options=ThreadOptions(
                model="specialist-model",
                sandbox_mode="read-only",
                working_directory=str(tmp_path),
                skip_git_repo_check=True,
            ),
            default_turn_options=TurnOptions(output_schema=schema),
            image_attachments={} if case == "image_denied" else {"diagram": str(image)},
            on_stream=on_stream,
            persist_session=case == "persist",
            failure_error_function=None,
        )
    )

    def approve(request):
        assert request.details["tool"] == "codex_specialist"
        assert request.details["arguments"] == arguments
        approvals.append(request.kind)
        return case != "approval_denied"

    async def run():
        with (
            patch.multiple(
                "openai_agents.codex.engine",
                _native=lambda: SimpleNamespace(Engine=lambda _: peer, codex_version="0.172.0"),
                import_module=lambda _: SimpleNamespace(bundled_codex_path=lambda: Path("/unused")),
            ),
            patch(
                "openai_agents.classic.extensions.experimental.codex.exec.asyncio.create_subprocess_exec",
                side_effect=spawn,
            ),
            patch.object(Path, "open", watch_open),
        ):
            agent = Agent(
                model="parent",
                tools=[] if case == "unregistered" else [tool],
                approval_handler=None if case == "no_approval" else approve,
            )
            if case in {"image_denied", "unregistered"}:
                with pytest.raises((EngineError, ToolError)):
                    await agent.run("Use the explicit CLI specialist", environment=None)
            else:
                await agent.run("Use the explicit CLI specialist", environment=None)
                if case in {"thread_reuse", "persist"}:
                    first = json.loads(peer.callback_result["contentItems"][0]["text"])
                    assert first["thread_id"] == "resume-id"
                    if case == "thread_reuse":
                        arguments["thread_id"] = first["thread_id"]
                    items.clear()
                    streamed.clear()
                    await agent.run("Resume the explicit specialist", environment=None)

    asyncio.run(asyncio.wait_for(run(), 5))
    if case in {"resume", "thread_reuse", "persist", "image_allowed"}:
        assert len(calls) == (2 if case in {"thread_reuse", "persist"} else 1)
        if len(calls) == 2:
            assert "resume" not in calls[0][0]
        command, env = calls[-1]
        assert command[0] == "/synthetic/codex"
        assert "resume" in command and command[-2:] == ("resume-id", "-")
        assert command[command.index("--model") + 1] == "specialist-model"
        assert command[command.index("--sandbox") + 1] == "read-only"
        assert command[command.index("--cd") + 1] == str(tmp_path)
        assert "--skip-git-repo-check" in command
        assert schemas == [schema] * len(calls)
        result = json.loads(peer.callback_result["contentItems"][0]["text"])
        assert result["thread_id"] == "resume-id"
        assert result["usage"] == {"input_tokens": 11, "cached_input_tokens": 3, "output_tokens": 5}
        assert result["response"] == '{"answer":"ok"}'
        assert [item.id for item in items] == ["reason", "message"]
        assert "turn.completed" in streamed
        assert reads == ([b"SYNTHETIC IMAGE"] if case == "image_allowed" else [])
        assert "CODEX_API_KEY" not in env["env"]
    else:
        assert not calls and not reads and not items
    assert opened_images == ([image] if case == "image_allowed" else [])
    assert approvals == (
        []
        if case in {"unregistered", "no_approval"}
        else ["function_tool"] * (2 if case in {"thread_reuse", "persist"} else 1)
    )


@pytest.mark.parametrize(
    "options",
    [CodexToolOptions(is_enabled=False), CodexToolOptions(use_run_context_thread_id=True)],
)
def test_classic_context_options_are_not_silently_reinterpreted(options):
    with pytest.raises(ValueError, match="explicit thread IDs"):
        _recipe.cli_specialist(options)
