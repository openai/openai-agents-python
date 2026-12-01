"""Check the effective home configuration across real, cold session resumes."""

from __future__ import annotations

import json
from contextlib import aclosing

import pytest

from agents import Agent, RunConfig, Runner
from agents.memory.resumable_session import ResumableSession
from agents.models.codex import CodexProvider
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "rules", [("home-one-rule", "home-two-rule", None), (None, "home-one-rule")]
)
async def test_cold_restore_uses_current_developer_instructions(
    tmp_path, monkeypatch, model_endpoint, session_ids, rules
):
    port, requests, items = model_endpoint
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    first = codex_fixture(tmp_path, port, monkeypatch)
    literal = "<developer_instructions>user literal</developer_instructions>"
    previous = []
    for index, rule in enumerate(rules):
        if index == 0:
            provider = first
            home = tmp_path / "codex"
        else:
            session = await ResumableSession.resume(store, session.session_id)
            home = tmp_path / f"home-{index}"
            home.mkdir()
            monkeypatch.setenv("CODEX_HOME", str(home))
            provider = CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        if rule:
            (home / "config.toml").write_text(f'developer_instructions = "{rule}"\n')
        items.append(final_message())
        async with aclosing(provider):
            await Runner.run(
                agent,
                [
                    {"role": "developer", "content": "application message"},
                    {"role": "user", "content": literal},
                ]
                if index == 0
                else f"next input {index}",
                session=session,
                run_config=RunConfig(model_provider=provider, tracing_disabled=True),
            )
        assert len(requests) == index + 1
        assert session_ids[index] == session_ids[0] and session_ids[0]
        parts = [
            (message.get("role"), part.get("text"))
            for message in requests[-1]["input"]
            for part in message.get("content", [])
        ]
        assert parts.count(("developer", "application message")) == 1
        assert parts.count(("user", literal)) == 1
        assert [text for role, text in parts if role == "developer" and text in rules and text] == (
            [rule] if rule else []
        )
        revision = json.loads(store.records[session.session_id])["revision"]
        snapshot = json.loads(json.loads(revision.partition(":codex:")[2])["snapshot"])
        saved = snapshot["items"]
        assert saved[: len(previous)] == previous
        assert len(saved) > len(previous)
        previous = saved
