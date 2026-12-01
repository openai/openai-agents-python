"""Skill catalogs in the ordered requests sent after a public session resumes."""

import json

import pytest

from agents import Agent
from agents.memory.resumable_session import ResumableSession
from agents.models._codex_state import _ThreadState
from agents.models.codex import CodexProvider
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)
from .test_codex_thread_checkpoint import run


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("change", ["unchanged", "edit-then-remove"])
async def test_skill_history_across_cold_resumes(
    tmp_path, monkeypatch, model_endpoint, session_ids, streamed, change
):
    port, requests, items = model_endpoint
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    first = codex_fixture(tmp_path, port, monkeypatch, extra=["skills.bundled.enabled=false"])
    skills = tmp_path / "codex" / "skills"

    def install(name, description):
        path = skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: {name}\ndescription: {description}\n---\nBody.\n")
        return path

    skill = install("alpha", "first description")
    install("zulu", "unchanged description")
    snapshots = []

    async def turn(text):
        if not snapshots:
            active, provider = session, first
        else:
            active = await ResumableSession.resume(store, session.session_id)
            provider = CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        items.append(final_message())
        result = await run(agent, text, active, tmp_path, streamed, provider=provider)
        assert result.final_output == "done"
        row = store.checkpoint(session.session_id)
        _, state = _ThreadState.unpack(row["revision"])
        assert state is not None
        saved = json.loads(state.snapshot)
        if snapshots:
            previous = snapshots[-1]
            assert saved["thread_id"] == previous["thread_id"]
            assert saved["items"][: len(previous["items"])] == previous["items"]
        snapshots.append(saved)
        assert len(requests) == len(snapshots)
        assert session_ids[-1] == session_ids[0] == saved["thread_id"]
        return [
            (item["role"], [part["text"] for part in item["content"]])
            for item in requests[-1]["input"]
            if item.get("type") == "message"
        ]

    literal = "<skills_instructions>literal caller text</skills_instructions>"
    initial = await turn(literal)
    assert initial[-1] == ("user", [literal])
    catalogs = [
        parts
        for role, parts in initial
        if role == "developer" and parts[0].startswith("<skills_instructions>\n")
    ]
    (group,) = catalogs
    catalog = group[0]
    assert group[1].startswith("<permissions instructions>")
    assert group[2].startswith("<collaboration_mode>")
    assert "- alpha: first description (file: " in catalog
    assert "- zulu: unchanged description (file: " in catalog

    current = catalog
    edited, removed = [], []
    if change == "edit-then-remove":
        install("alpha", "second description")
        current = catalog.replace("first description", "second description")
        edited = [("developer", [current])]
    second = await turn("second")
    if change == "edit-then-remove":
        skill.unlink()
        remaining = "".join(
            line for line in current.splitlines(keepends=True) if not line.startswith("- alpha: ")
        )
        removed = [("developer", [remaining])]
    third = await turn("third")

    assert second == [*initial, ("assistant", ["done"]), *edited, ("user", ["second"])]
    assert third == [*second, ("assistant", ["done"]), *removed, ("user", ["third"])]
