"""Check the effective home configuration across real, cold session resumes."""

from __future__ import annotations

import json
from contextlib import aclosing

import pytest

from agents import Agent, RunConfig, Runner
from agents.memory.resumable_session import ResumableSession
from agents.models.codex import CodexProvider
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_children import catalog as catalog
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


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("model_name", "current"),
    [("v1", "Use the new route."), ("v2", "Use the new route."), ("v2", None)],
)
async def test_live_resume_uses_current_model_prompt_and_preserves_provider_instructions(
    tmp_path, monkeypatch, model_endpoint, catalog, model_name, current
):
    from agents.models._codex_session import Session

    path = tmp_path / "catalog.json"
    models = json.loads(path.read_text())
    for model in models["models"]:
        model["base_instructions"] = f"Base for {model['slug']}."
    path.write_text(json.dumps(models))
    port, requests, items = model_endpoint
    items.extend([final_message(), final_message(), final_message()])
    provider_rule = "Keep the provider rule."
    options = [*catalog, f"developer_instructions={json.dumps(provider_rule)}"]
    provider = codex_fixture(tmp_path, port, monkeypatch, options)
    first = Agent(name="first", model="v1", instructions="Use the old route.")
    second = Agent(name="second", model=model_name, instructions=current)
    async with aclosing(provider):
        async with Session(first, provider, environment=None) as session:
            await session.run("Start.")
            saved = session.snapshot()
        async with Session(second, provider, environment=None, state=saved) as resumed:
            await resumed.run("Continue.")
            saved = resumed.snapshot()
        cleared = Agent(name="cleared", model=model_name)
        async with Session(cleared, provider, environment=None, state=saved) as reopened:
            await reopened.run("Clear the route.")

    assert len(requests) == 3
    first_prompt = "Base for v1.\n\nUse the old route."
    current_prompt = f"Base for {model_name}." + (f"\n\n{current}" if current else "")
    expected = [first_prompt, current_prompt, f"Base for {model_name}."]
    for index, request in enumerate(requests):
        developer = [
            part["text"]
            for item in request["input"]
            if item.get("role") == "developer"
            for part in item["content"]
            if "text" in part
        ]
        # Core can also include the effective prompt in its model-switch notice.
        # The SDK must not add the agent suffix as a separate developer instruction.
        assert developer[0] == expected[index]
        assert developer.count(provider_rule) == 1
        assert "Use the old route." not in developer
        if current:
            assert current not in developer
            if index == 2:
                assert all(current not in text for text in developer)
        meta = json.loads(request["client_metadata"]["x-codex-turn-metadata"])
        assert meta["thread_source"] == "user"
