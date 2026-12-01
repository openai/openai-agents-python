"""Ordinary Runner calls keep their hook behavior across a saved session."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path

import pytest

from agents import Agent, RunConfig, Runner
from agents.memory.resumable_session import ResumableSession
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)


def _install_hook(
    home: Path,
    event: str,
    *,
    matcher: str | None = None,
    block: bool = False,
    context: str = "fixture-start",
) -> Path:
    script = home / "hook.py"
    script.write_text(
        """import json, sys
from pathlib import Path

log = Path(__file__).with_name("effects")
payload = json.load(sys.stdin)
with log.open("a") as f:
    print(payload.get("source", sys.argv[2]), file=f)
count = len(log.read_text().splitlines())
if count == 2 and sys.argv[1] == "block":
    print(json.dumps({"continue": False, "stopReason": "stop on second startup"}))
else:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": payload["hook_event_name"], "additionalContext": f"{sys.argv[2]}-{count}"
    }}))
"""
    )
    args = [sys.executable, "-I", str(script), "block" if block else "continue", context]
    command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
    handler = {"type": "command", "command": command, "timeout": 10, "async": False}
    group = {"hooks": [handler], **({"matcher": matcher} if matcher is not None else {})}
    hooks = home / "hooks.json"
    hooks.write_text(json.dumps({"hooks": {event: [group]}}))
    # Approve only this fixture declaration, using Core's normalized hook identity.
    name = {"SessionStart": "session_start", "UserPromptSubmit": "user_prompt_submit"}[event]
    identity = json.dumps({"event_name": name, **group}, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(identity.encode()).hexdigest()
    key = json.dumps(f"{hooks.resolve()}:{name}:0:0")
    (home / "config.toml").write_text(f'[hooks.state.{key}]\ntrusted_hash = "sha256:{digest}"\n')
    return home / "effects"


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "matcher,block", [("startup", False), ("startup", True), ("resume", False)]
)
async def test_session_start_on_next_runner_call(
    tmp_path, monkeypatch, model_endpoint, matcher, block
):
    port, requests, items = model_endpoint
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    provider = codex_fixture(tmp_path, port, monkeypatch, extra=("features.hooks=true",))
    async with aclosing(provider):
        effects = _install_hook(tmp_path / "codex", "SessionStart", matcher=matcher, block=block)
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        items.extend([final_message(), final_message()])
        await Runner.run(agent, "first", session=session, run_config=config)
        session = await ResumableSession.resume(store, session.session_id)
        if block:
            with pytest.raises(RuntimeError, match="Codex finished without a completed response"):
                await Runner.run(agent, "second", session=session, run_config=config)
        else:
            result = await Runner.run(agent, "second", session=session, run_config=config)
            assert result.final_output == "done"

    assert (effects.read_text().splitlines() if effects.exists() else []) == (
        ["startup", "startup"] if matcher == "startup" else []
    )
    assert len(requests) == (1 if block else 2)
    for index, request in enumerate(requests, start=1):
        text = json.dumps(request["input"])
        assert text.count("fixture-start-") == int(matcher == "startup")
        if matcher == "startup":
            assert f"fixture-start-{index}" in text
    assert json.loads(store.records[session.session_id])["status"] == (
        "active" if block else "ready"
    )


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("change", ["replace", "remove"])
async def test_prompt_hook_uses_only_current_context(
    tmp_path, monkeypatch, model_endpoint, streamed, change
):
    port, requests, items = model_endpoint
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    items.extend([final_message(), final_message()])
    home = tmp_path / "codex"
    provider = codex_fixture(tmp_path, port, monkeypatch, extra=("features.hooks=true",))
    async with aclosing(provider):
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        effects = _install_hook(home, "UserPromptSubmit", context="fixture-prompt-old")
        for prompt in ("first", "second"):
            if prompt == "second":
                if change == "replace":
                    _install_hook(home, "UserPromptSubmit", context="fixture-prompt-new")
                else:
                    (home / "hooks.json").unlink()
                    (home / "config.toml").unlink()
                session = await ResumableSession.resume(store, session.session_id)
            if streamed:
                result = Runner.run_streamed(agent, prompt, session=session, run_config=config)
                async for _ in result.stream_events():
                    pass
            else:
                result = await Runner.run(agent, prompt, session=session, run_config=config)
            assert result.final_output == "done"

    assert effects.read_text().splitlines() == (
        ["fixture-prompt-old", "fixture-prompt-new"]
        if change == "replace"
        else ["fixture-prompt-old"]
    )
    assert len(requests) == 2
    messages = [
        [
            (item["role"], text)
            for item in request["input"]
            for part in item.get("content", [])
            if (text := part.get("text", "")) in ("first", "second", "done")
            or text.startswith("fixture-prompt-")
        ]
        for request in requests
    ]
    second = [("user", "first"), ("assistant", "done"), ("user", "second")]
    if change == "replace":
        second.append(("developer", "fixture-prompt-new-2"))
    assert messages == [
        [("user", "first"), ("developer", "fixture-prompt-old-1")],
        second,
    ]
