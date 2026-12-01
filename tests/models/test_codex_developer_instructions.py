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
    "rules", [("home-one-rule", "home-two-rule", None), (None, "home-one-rule", "home-one-rule")]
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
    replay = MemoryStore()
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
        added = index > 0 and rules[index - 1] is None and rule is not None
        assert session_ids[index]
        if index and not added:
            assert session_ids[index] == session_ids[index - 1]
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
        if not added:
            assert saved[: len(previous)] == previous
            assert len(saved) > len(previous)
        previous = saved
        if index == 0 and rule is None:
            # Replay the identical SDK transcript without the optional native checkpoint.
            row = store.checkpoint(session.session_id)
            replay.records[session.session_id] = json.dumps(
                {**row, "revision": row["revision"].split(":codex:", 1)[0]}
            )

    if rules[0] is None:
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home-1"))
        session = await ResumableSession.resume(replay, session.session_id)
        items.append(final_message())
        async with aclosing(
            CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        ) as provider:
            await Runner.run(
                agent,
                "next input 1",
                session=session,
                run_config=RunConfig(model_provider=provider, tracing_disabled=True),
            )

        def ordered_input(request):
            return [{k: v for k, v in item.items() if k != "id"} for item in request["input"]]

        assert ordered_input(requests[1]) == ordered_input(requests[-1])
        assert session_ids[1] != session_ids[0]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "source,change",
    [(source, change) for source in ("text", "file") for change in ("replace", "remove", "same")]
    + [("text", "unknown")],
)
async def test_cold_restore_uses_current_model_base(
    tmp_path, monkeypatch, model_endpoint, session_ids, source, change
):
    port, requests, items = model_endpoint
    store = MemoryStore()
    session = await ResumableSession.create(store)
    sid = session.session_id
    first = codex_fixture(tmp_path, port, monkeypatch)
    agent = Agent(name="test")
    old, new = "original-base-marker", "replacement-base-marker"
    literal = f"<model_instructions>{old}</model_instructions>"
    home = tmp_path / "codex"
    config = home / "config.toml"
    base_file = home / "base.txt"

    def configure(value):
        if value is None:
            config.write_text("")
            base_file.unlink(missing_ok=True)
        elif source == "file":
            base_file.write_text(value)
            config.write_text(f"model_instructions_file = {json.dumps(str(base_file))}\n")
        else:
            config.write_text(f"instructions = {json.dumps(value)}\n")

    async def turn(provider, current, value):
        items.append(final_message())
        async with aclosing(provider):
            result = await Runner.run(
                agent,
                value,
                session=current,
                run_config=RunConfig(model_provider=provider, tracing_disabled=True),
            )
            assert result.final_output == "done"

    def snapshot():
        revision = store.checkpoint(sid)["revision"]
        return json.loads(revision.split(":codex:", 1)[1])["snapshot"]

    configure(old)
    await turn(
        first,
        session,
        [{"role": "developer", "content": literal}, {"role": "user", "content": "first"}],
    )
    original = snapshot()
    assert "model.base_instructions" in original
    # Replay the same SDK transcript without its optional native prefix.
    row = store.checkpoint(sid)
    replay = MemoryStore()
    replay.records[sid] = json.dumps({**row, "revision": row["revision"].split(":codex:", 1)[0]})
    if change == "unknown":
        # An older incremental window may lack the kind identifying its saved base.
        nonce, saved = row["revision"].split(":codex:", 1)
        binding = json.loads(saved)
        binding["snapshot"] = original.replace('"model.base_instructions"', '"unknown"')
        store.records[sid] = json.dumps(
            {**row, "revision": nonce + ":codex:" + json.dumps(binding)}
        )
    configure({"same": old, "unknown": old, "replace": new, "remove": None}[change])

    async def resume(source_store, value):
        current = await ResumableSession.resume(source_store, sid)
        provider = CodexProvider(
            cwd=tmp_path, config_overrides=first._config_overrides, api_key="synthetic-fixture-key"
        )
        await turn(provider, current, value)

    await resume(store, "next")
    resumed = snapshot()
    await resume(replay, "next")
    await resume(store, "again")

    assert len(requests) == 4
    assert (session_ids[0] == session_ids[1]) == (change == "same")
    assert session_ids[1] == session_ids[3] and session_ids[1] != session_ids[2]
    # The serialized rollout ends in its items array. Compare its original bytes, including IDs.
    if change == "same":
        assert resumed.startswith(original.removesuffix("]}") + ",")
    assert snapshot().startswith(resumed.removesuffix("]}") + ",")
    for request in requests[1:]:
        text = json.dumps(request)
        assert text.count(literal) == 1
        assert text.count(old) == 1 + (change in ("same", "unknown"))
        assert text.count(new) == (change == "replace")
        assert [
            item["tools"] for item in request["input"] if item.get("type") == "additional_tools"
        ] == [
            item["tools"] for item in requests[2]["input"] if item.get("type") == "additional_tools"
        ]
