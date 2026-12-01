"""Public session turns across a fresh provider and an opaque native snapshot."""

from __future__ import annotations

import asyncio
import base64
import json
import zlib
from contextlib import aclosing
from typing import Any

import pytest

from agents import Agent, AgentHooks, RunConfig, Runner, function_tool
from agents.memory.resumable_session import ResumableSession, ResumableSessionError
from agents.models._codex_state import _ThreadState
from agents.models.codex import CodexProvider
from agents.result import RunResult, RunResultStreaming
from tests.memory.test_resumable_session import MemoryStore

from .test_codex_children import catalog as catalog
from .test_codex_mutable_tool_hooks import (
    audio_model_endpoint as audio_model_endpoint,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)
from .test_codex_provider import FakeThread, threads as threads


def saved_thread_state(revision: str) -> tuple[str, _ThreadState]:
    nonce, state = _ThreadState.unpack(revision)
    assert state is not None
    return nonce, state


def without_policy(nonce: str, state: _ThreadState, key: str) -> str:
    snapshot = json.loads(state.snapshot)
    snapshot.pop(key, None)
    return state.model_copy(update={"snapshot": json.dumps(snapshot)}).pack(nonce)


class SnapshotThread(FakeThread):
    # Only the native boundary can prove when the thread was captured and which history it read.
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.captured: list[str] = []
        self.tools: list[dict[str, Any]] = []

    async def _snapshot(self, turn_id: str) -> str:
        assert not self.closed and turn_id == "turn_1"
        self.captured.append(turn_id)
        return json.dumps({"private": self.text, "native_only": "rollout marker"})


async def run(agent, value, session, cwd, streamed, *, provider=None, **config):
    async with aclosing(provider or CodexProvider(cwd=cwd)) as provider:
        settings = RunConfig(model_provider=provider, tracing_disabled=True, **config)
        if streamed:
            result = Runner.run_streamed(agent, value, session=session, run_config=settings)
            async for _ in result.stream_events():
                pass
            return result
        return await Runner.run(agent, value, session=session, run_config=settings)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_native_prefix_across_fresh_provider(tmp_path, threads, streamed):
    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    first, second = SnapshotThread("one"), SnapshotThread("two")
    queue.extend([first, second])
    agent = Agent(name="test")
    assert (await run(agent, "hello", session, tmp_path, streamed)).final_output == "one"
    row = json.loads(store.records[session.session_id])
    assert set(row) == {"version", "revision", "status", "history", "run_state"}
    assert row["status"] == "ready" and row["version"] == 1
    assert "rollout marker" not in json.dumps(row["history"])
    fresh = await ResumableSession.resume(store, session.session_id)
    result = await run(agent, "again", fresh, tmp_path, not streamed)
    assert result.final_output == "two"
    assert result._resumable_binding is not None
    assert len(result._resumable_binding.revision) == 32
    assert "rollout marker" not in repr((result, result._resumable_binding, fresh._checkpoint))
    assert first.settings["_thread_state"] is None and first.captured == ["turn_1"]
    assert isinstance(second.settings["_thread_state"], str)
    assert json.loads(second.settings["_thread_state"])["private"] == "one"
    assert second.history == []
    assert [part["text"] for part in second.inputs] == ["again"]
    assert second.captured == ["turn_1"] and first.closed and second.closed


class PausedReadyStore(MemoryStore):
    """Let a second worker read the first completed turn before its save returns."""

    def __init__(self) -> None:
        super().__init__()
        self.ready = asyncio.Event()
        self.ack = asyncio.Event()

    async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
        written = await super().save(session_id, value, expected=expected)
        row = json.loads(value)
        if written and row["status"] == "ready" and row["history"] and not self.ready.is_set():
            self.ready.set()
            await self.ack.wait()
        return written


@pytest.mark.asyncio
@pytest.mark.parametrize("lose", ["public", "native"])
@pytest.mark.parametrize("cold", [False, True])
async def test_lost_ready_acknowledgment(tmp_path, threads, lose, cold):
    class LostAckStore(MemoryStore):
        lost = False

        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            written = await super().save(session_id, value, expected=expected)
            if written and expected and json.loads(value)["status"] == "ready":
                phase = "public" if json.loads(expected)["status"] == "active" else "native"
                if not self.lost and phase == lose:
                    self.lost = True
                    raise TimeoutError("acknowledgment lost after commit")
            return written

    queue, _ = threads
    first, second = SnapshotThread("one"), SnapshotThread("two")
    queue.extend([first, second])
    agent = Agent(name="test")
    store = LostAckStore()
    session = await ResumableSession.create(store)
    assert (await run(agent, "hello", session, tmp_path, False)).final_output == "one"
    assert store.lost
    if cold:
        session = await ResumableSession.resume(store, session.session_id)
    result = await run(agent, "again", session, tmp_path, False)
    assert result.final_output == "two"
    assert not second.history
    assert store.checkpoint(session.session_id)["history"] == result.to_input_list()


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["reader", "writer", "reserialized"])
async def test_public_checkpoint_visible_before_native_save(tmp_path, threads, race):
    queue, _ = threads
    second = SnapshotThread("two")
    queue.extend([SnapshotThread("one"), second, SnapshotThread("three")])
    agent = Agent(name="test")
    store = PausedReadyStore()
    session = await ResumableSession.create(store)
    sid = session.session_id
    first = asyncio.create_task(run(agent, "hello", session, tmp_path, False))
    try:
        await asyncio.wait_for(store.ready.wait(), 5)
        other = await ResumableSession.resume(store, sid)
        if race == "writer":
            winner = await run(agent, "again", other, tmp_path, False)
            winning_row = store.records[sid]
    finally:
        store.ack.set()
        completed = await asyncio.wait_for(first, 5)
    assert completed.final_output == "one"
    if race == "reserialized":
        # Even a semantically identical record is a different compare-and-swap value.
        current = store.records[sid]
        changed = current + "\n"
        assert await store.save(sid, changed, expected=current)
        with pytest.raises(ResumableSessionError) as stale:
            await run(agent, "stale", other, tmp_path, False)
        assert stale.value.reason == "conflict"
        assert store.records[sid] == changed
        return
    if race == "writer":
        assert [item["content"][0]["text"] for item in second.history] == ["hello", "one"]
        assert store.records[sid] == winning_row
        # The first handle cannot replace a different public revision.
        with pytest.raises(ResumableSessionError) as stale:
            await run(agent, "stale", session, tmp_path, False)
        assert stale.value.reason == "conflict"
        assert store.records[sid] == winning_row
    else:
        # A handle loaded before enrichment can still claim that same public revision.
        winner = await run(agent, "again", other, tmp_path, False)
    assert winner.final_output == "two"
    history = winner.to_input_list()
    assert history[: len(completed.to_input_list())] == completed.to_input_list()
    assert store.checkpoint(sid)["history"] == history
    fresh = await ResumableSession.resume(store, sid)
    final = await run(agent, "last", fresh, tmp_path, False)
    assert final.final_output == "three"
    assert final.to_input_list()[: len(history)] == history


@pytest.mark.asyncio
async def test_cancel_after_public_commit_leaves_recoverable_turn(tmp_path, threads):
    queue, _ = threads
    second = SnapshotThread("two")
    queue.extend([SnapshotThread("one"), second])
    agent = Agent(name="test")
    store = PausedReadyStore()
    session = await ResumableSession.create(store)
    first = asyncio.create_task(run(agent, "hello", session, tmp_path, False))
    try:
        await asyncio.wait_for(store.ready.wait(), 5)
        committed = store.records[session.session_id]
        first.cancel()
    finally:
        store.ack.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 5)
    assert store.records[session.session_id] == committed
    fresh = await ResumableSession.resume(store, session.session_id)
    assert (await run(agent, "again", fresh, tmp_path, False)).final_output == "two"
    assert [item["content"][0]["text"] for item in second.history] == ["hello", "one"]


def _is_ready_update(expected: str | None, value: str) -> bool:
    return (
        expected is not None
        and json.loads(expected)["status"] == "ready"
        and json.loads(value)["status"] == "ready"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("after_write", [False, True], ids=["before", "after"])
async def test_store_cancels_optional_save(tmp_path, threads, streamed, after_write):
    class Store(MemoryStore):
        wrote: bool | None = None

        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            if self.wrote is None and _is_ready_update(expected, value):
                self.wrote = after_write and await super().save(
                    session_id, value, expected=expected
                )
                ack: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                ack.cancel()
                return await ack
            return await super().save(session_id, value, expected=expected)

    queue, _ = threads
    queue.extend([SnapshotThread("one"), SnapshotThread("two")])
    agent = Agent(name="test")
    store = Store()
    session = await ResumableSession.create(store)
    result = await run(agent, "hello", session, tmp_path, streamed)
    assert store.wrote is after_write
    assert result.final_output == "one"
    assert store.checkpoint(session.session_id)["history"] == result.to_input_list()
    continued = await run(agent, "again", session, tmp_path, streamed)
    assert continued.final_output == "two"
    history = result.to_input_list()
    assert continued.to_input_list()[: len(history)] == history


@pytest.mark.asyncio
async def test_caller_cancel_waits_for_optional_save(tmp_path, threads):
    saving = asyncio.Event()
    release = asyncio.Event()
    settled = asyncio.Event()

    class Store(MemoryStore):
        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            if _is_ready_update(expected, value):
                saving.set()
                await release.wait()
                written = await super().save(session_id, value, expected=expected)
                assert written
                settled.set()
                return written
            return await super().save(session_id, value, expected=expected)

    queue, _ = threads
    queue.append(SnapshotThread("one"))
    session = await ResumableSession.create(Store())

    async def run_once():
        with pytest.raises(asyncio.CancelledError):
            await run(Agent(name="test"), "hello", session, tmp_path, False)
        assert settled.is_set()

    first = asyncio.create_task(run_once())
    try:
        await asyncio.wait_for(saving.wait(), 5)
        first.cancel()
        await asyncio.sleep(0)
        assert not first.done()
    finally:
        release.set()
        await asyncio.wait_for(first, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold", [False, True])
async def test_next_claim_fits_exact_ready_byte_limit(tmp_path, threads, cold):
    class LimitedStore(MemoryStore):
        limit: int | None = None

        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            if self.limit is not None and len(value.encode()) > self.limit:
                raise ValueError("checkpoint exceeds byte limit")
            return await super().save(session_id, value, expected=expected)

    queue, _ = threads
    second = SnapshotThread("two")
    queue.extend([SnapshotThread("one"), second])
    agent = Agent(name="test")
    store = LimitedStore()
    session = await ResumableSession.create(store)
    assert (await run(agent, "hello", session, tmp_path, False)).final_output == "one"
    # An otherwise identical "active" row would be one byte larger than "ready".
    store.limit = len(store.records[session.session_id].encode())
    if cold:
        session = await ResumableSession.resume(store, session.session_id)
    result = await run(agent, "again", session, tmp_path, False)
    assert result.final_output == "two"
    assert not second.history
    assert store.checkpoint(session.session_id)["history"] == result.to_input_list()


@pytest.mark.asyncio
async def test_changed_model_input_keeps_replay(tmp_path, threads):
    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    first, second = SnapshotThread("one"), SnapshotThread("two")
    queue.extend([first, second])
    agent = Agent(name="test")
    await run(agent, "hello", session, tmp_path, False)

    def replace_history(data):
        return type(data.model_data)(
            input=[
                {"role": "developer", "content": "replacement"},
                {"role": "user", "content": "new"},
            ],
            instructions=data.model_data.instructions,
        )

    await run(agent, "again", session, tmp_path, True, call_model_input_filter=replace_history)
    assert second.settings.get("_thread_state") is None
    assert [item["content"][0]["text"] for item in second.history] == ["replacement"]
    assert [part["text"] for part in second.inputs] == ["new"]
    assert "rollout marker" not in store.records[session.session_id]


@pytest.mark.asyncio
async def test_redacted_run_does_not_store_native_rollout(tmp_path, threads):
    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    first, second = SnapshotThread("original"), SnapshotThread("safe")
    queue.extend([first, second])
    agent = Agent(name="test")
    await run(agent, "hello", session, tmp_path, False)
    await run(agent, "again", session, tmp_path, True, redact_text=lambda text: text)
    assert "_thread_state" not in second.settings and not second.captured
    assert second.history and "rollout marker" not in store.records[session.session_id]
    assert json.loads(store.records[session.session_id])["version"] == 2


@pytest.mark.asyncio
async def test_sdk_approval_reuses_only_completed_prefix(tmp_path, threads):
    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    effects = []

    @function_tool(needs_approval=True)
    def record() -> str:
        effects.append("written")
        return "accepted"

    first = SnapshotThread("one")
    paused = SnapshotThread(
        call={"callId": "call_1", "namespace": None, "tool": "record", "arguments": {}}
    )
    final = SnapshotThread("done")
    queue.extend([first, paused, final])
    agent = Agent(name="test", tools=[record])
    await run(agent, "hello", session, tmp_path, False)
    pause = await run(agent, "record this", session, tmp_path, True)
    assert pause.interruptions and not paused.captured and not effects
    fresh = await ResumableSession.resume(store, session.session_id)
    state = await fresh.load_state(agent)
    state.approve(state.get_interruptions()[0])
    assert (await run(agent, state, fresh, tmp_path, False)).final_output == "done"
    assert effects == ["written"]
    assert isinstance(final.settings["_thread_state"], str)
    assert json.loads(final.settings["_thread_state"])["private"] == "one"
    assert [item["type"] for item in final.history] == [
        "message",
        "function_call",
        "function_call_output",
    ]
    assert final.history[-1]["output"] == "accepted"


@pytest.mark.asyncio
async def test_failed_save_does_not_publish_native_success(tmp_path, threads):
    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    thread = SnapshotThread("unacknowledged")
    queue.append(thread)
    store.block_checkpoint = store.fail_checkpoint = True
    events = []
    async with aclosing(CodexProvider(cwd=tmp_path)) as provider:
        result = Runner.run_streamed(
            Agent(name="test"),
            "hello",
            session=session,
            run_config=RunConfig(model_provider=provider, tracing_disabled=True),
        )

        async def drain():
            async for event in result.stream_events():
                events.append(getattr(event, "name", None))

        task = asyncio.create_task(drain())
        try:
            await asyncio.wait_for(store.saving.wait(), 5)
            assert not task.done() and "message_output_created" not in events
        finally:
            store.release.set()
            with pytest.raises(ResumableSessionError):
                await asyncio.wait_for(task, 5)
    assert thread.captured == ["turn_1"] and thread.closed
    assert json.loads(store.records[session.session_id])["status"] == "active"
    assert "rollout marker" not in store.records[session.session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["base64", "truncated", "trailing", "checksum", "json"])
async def test_malformed_compact_checkpoint(damage):
    raw = b'{"count":1,"sdk_digest":"digest","identity":"id","snapshot":"{}"}'
    compressed = zlib.compress(raw)
    if damage == "truncated":
        compressed = compressed[:-1]
    elif damage == "trailing":
        compressed += b"extra"
    elif damage == "checksum":
        compressed = compressed[:-1] + bytes([compressed[-1] ^ 1])
    elif damage == "json":
        compressed = zlib.compress(b"not json")
    payload = base64.b64encode(compressed).decode("ascii")
    if damage == "base64":
        payload += "!"
    store = MemoryStore()
    session = await ResumableSession.create(store)
    row = store.checkpoint(session.session_id)
    row["revision"] += ":codex-z1:" + payload
    store.records[session.session_id] = json.dumps(row)
    with pytest.raises(ResumableSessionError) as error:
        await ResumableSession.resume(store, session.session_id)
    assert error.value.reason == "malformed"


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("streamed", "legacy"),
    [pytest.param(False, False, id="False"), pytest.param(True, False, id="True"), (False, True)],
)
async def test_embedded_thread_identity_after_cold_restore(
    tmp_path, monkeypatch, model_endpoint, session_ids, streamed, legacy
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    class LimitedStore(MemoryStore):
        async def save(self, session_id: str, value: str, *, expected: str | None) -> bool:
            if len(value.encode("utf-8")) > 65_535:
                raise ValueError("Checkpoint exceeds the store's byte limit.")
            return await super().save(session_id, value, expected=expected)

    port, requests, items = model_endpoint
    usage = {
        "input_tokens": 10,
        "output_tokens": 2,
        "total_tokens": 12,
        "input_tokens_details": {"cached_tokens": 1},
        "output_tokens_details": {"reasoning_tokens": 1},
    }
    items.extend([(final_message(), usage), (final_message(), usage)])
    store = LimitedStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", model_settings={"preserve_raw_usage": True})
    first = codex_fixture(tmp_path, port, monkeypatch)
    async with aclosing(first):
        result = await Runner.run(
            agent,
            "first input",
            session=session,
            run_config=RunConfig(model_provider=first, tracing_disabled=True),
        )
    assert result.final_output == "done"

    # Check the stored format independently of the reader and reconstruct the old plain JSON.
    row = store.checkpoint(session.session_id)
    nonce, encoded = row["revision"].split(":codex-z1:")
    payload = zlib.decompress(base64.b64decode(encoded, validate=True)).decode("utf-8")
    before = json.loads(json.loads(payload)["snapshot"])
    assert before["version"] == 1 and "codex_revision" not in before
    if legacy:
        row["revision"] = nonce + ":codex:" + payload
        store.records[session.session_id] = json.dumps(row)
    fresh = await ResumableSession.resume(store, session.session_id)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "fresh-home"))
    (tmp_path / "fresh-home").mkdir()
    async with aclosing(
        CodexProvider(
            cwd=tmp_path, config_overrides=first._config_overrides, api_key="synthetic-fixture-key"
        )
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        observed: RunResult | RunResultStreaming
        if streamed:
            stream = Runner.run_streamed(agent, "next input", session=fresh, run_config=config)
            async for _ in stream.stream_events():
                pass
            observed = stream
        else:
            result = await Runner.run(agent, "next input", session=fresh, run_config=config)
            observed = result
    assert observed.final_output == "done"
    _, saved = saved_thread_state(store.checkpoint(session.session_id)["revision"])
    after = json.loads(saved.snapshot)
    assert after["thread_id"] == before["thread_id"]
    assert len(after["items"]) > len(before["items"])
    assert after["items"][: len(before["items"])] == before["items"]
    used = observed.context_wrapper.usage
    assert (used.input_tokens, used.output_tokens, used.total_tokens) == (10, 2, 12)
    raw_usage = observed.raw_responses[0].raw_usage
    assert raw_usage is not None
    raw = raw_usage["token_count"]["total_token_usage"]
    assert (raw["input_tokens"], raw["output_tokens"], raw["total_tokens"]) == (10, 2, 12)
    assert raw["cached_input_tokens"] == raw["reasoning_output_tokens"] == 1
    assert len(requests) == 2 and session_ids[0] and session_ids[0] == session_ids[1]
    text = json.dumps(requests[-1]["input"])
    assert text.count("first input") == text.count("next input") == 1
    assert sum(item.get("role") == "assistant" for item in requests[-1]["input"]) == 1


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("before", "after", "legacy", "streamed", "reuse"),
    [
        pytest.param("on", "off", False, False, False, id="disable"),
        pytest.param("on", "off", False, True, False, id="disable-streamed"),
        pytest.param("off", "on", False, False, False, id="enable"),
        pytest.param("on", "no-time", False, False, False, id="hide-time"),
        pytest.param("no-time", "on", False, True, False, id="show-time"),
        pytest.param("on", "per-environment", False, False, False, id="environment-format"),
        pytest.param("on", "utc", False, False, False, id="utc-date"),
        pytest.param("on", "deferred", False, False, False, id="environment-instructions"),
        pytest.param("on", "on", False, False, True, id="unchanged"),
        pytest.param("off", "off-no-time", False, True, True, id="masked-time"),
        pytest.param("on", "off", True, False, False, id="legacy-disable"),
    ],
)
async def test_resume_uses_current_environment_context(
    tmp_path, monkeypatch, model_endpoint, session_ids, before, after, legacy, streamed, reuse
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    items.extend([final_message() for _ in range(4)])
    store, replay = MemoryStore(), MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    first = codex_fixture(tmp_path, port, monkeypatch)
    literal = "<environment_context>\n  <cwd>/literal/caller</cwd>\n</environment_context>"

    def configure(policy):
        settings = {
            "on": "include_environment_context = true",
            "off": "include_environment_context = false",
            "no-time": "include_environment_context_time = false",
            "off-no-time": (
                "include_environment_context = false\ninclude_environment_context_time = false"
            ),
            "per-environment": "features.per_environment_context = true",
            "utc": "features.utc_environment_date = true",
            "deferred": "features.deferred_executor = true",
        }
        (tmp_path / "codex" / "config.toml").write_text(settings[policy])

    def snapshot():
        revision = store.checkpoint(session.session_id)["revision"]
        return json.loads(saved_thread_state(revision)[1].snapshot)

    async def resume(source, text):
        fresh = await ResumableSession.resume(source, session.session_id)
        provider = CodexProvider(
            cwd=tmp_path, config_overrides=first._config_overrides, api_key="synthetic-fixture-key"
        )
        result = await run(agent, text, fresh, tmp_path, streamed, provider=provider)
        assert result.final_output == "done"

    configure(before)
    result = await run(agent, literal, session, tmp_path, streamed, provider=first)
    assert result.final_output == "done"
    original = snapshot()
    row = store.checkpoint(session.session_id)
    nonce, saved = saved_thread_state(row["revision"])
    # Replay the same SDK history without its optional native snapshot as the wire control.
    replay.records[session.session_id] = json.dumps({**row, "revision": nonce})
    if legacy:
        row["revision"] = without_policy(nonce, saved, "environment_policy")
        store.records[session.session_id] = json.dumps(row)

    configure(after)
    await resume(store, "next")
    second = snapshot()
    await resume(replay, "next")
    await resume(store, "last")
    third = snapshot()

    def dialogue(request):
        return [
            (item["role"], part["text"])
            for item in request["input"]
            if item.get("role") in ("user", "assistant")
            for part in item["content"]
        ]

    assert len(requests) == 4
    first_turn = dialogue(requests[0])
    assert first_turn[-1] == ("user", literal)
    assert len(first_turn) == (1 if before == "off" else 2)
    expected = dialogue(requests[2])
    assert expected[-3:] == [("user", literal), ("assistant", "done"), ("user", "next")]
    if after in ("off", "off-no-time"):
        assert len(expected) == 3
    else:
        assert len(expected) == 4 and "<environment_context>" in expected[0][1]
        assert ("<current_date" in expected[0][1]) == (after != "no-time")
    assert dialogue(requests[1]) == expected
    assert dialogue(requests[3]) == [*expected, ("assistant", "done"), ("user", "last")]
    assert session_ids[0] and (session_ids[0] == session_ids[1]) == reuse
    assert session_ids[1] != session_ids[2] and session_ids[1] == session_ids[3]
    assert (original["thread_id"] == second["thread_id"]) == reuse
    if reuse:
        assert second["items"][: len(original["items"])] == original["items"]
    else:
        # Fresh threads assign different item IDs to the same model input.
        def without_ids(request):
            return [{k: v for k, v in item.items() if k != "id"} for item in request["input"]]

        assert without_ids(requests[1]) == without_ids(requests[2])
    assert third["thread_id"] == second["thread_id"]
    assert len(third["items"]) > len(second["items"])
    assert third["items"][: len(second["items"])] == second["items"]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    "flag", ["include_permissions_instructions", "include_collaboration_mode_instructions"]
)
@pytest.mark.parametrize(
    ("before", "after", "legacy", "streamed"),
    [
        pytest.param(True, False, False, False, id="disable"),
        pytest.param(True, False, False, True, id="disable-streamed"),
        pytest.param(False, True, False, False, id="enable"),
        pytest.param(False, True, False, True, id="enable-streamed"),
        pytest.param(True, True, True, False, id="legacy"),
        pytest.param(True, False, True, True, id="legacy-disable-streamed"),
    ],
)
async def test_resume_uses_current_instruction_sections(
    tmp_path, monkeypatch, model_endpoint, session_ids, flag, before, after, legacy, streamed
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    items.extend(final_message() for _ in range(4))
    store, replay = MemoryStore(), MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    first = codex_fixture(tmp_path, port, monkeypatch)
    config = tmp_path / "codex" / "config.toml"
    literal = (
        "<permissions instructions>literal</permissions instructions>"
        "<collaboration_mode>literal</collaboration_mode>"
    )

    async def resume(source, text):
        fresh = await ResumableSession.resume(source, session.session_id)
        provider = CodexProvider(
            cwd=tmp_path, config_overrides=first._config_overrides, api_key="synthetic-fixture-key"
        )
        result = await run(agent, text, fresh, tmp_path, streamed, provider=provider)
        assert result.final_output == "done"

    config.write_text(f"{flag} = {json.dumps(before)}\ninclude_environment_context = false\n")
    result = await run(agent, literal, session, tmp_path, streamed, provider=first)
    assert result.final_output == "done"
    row = store.checkpoint(session.session_id)
    nonce, saved = saved_thread_state(row["revision"])
    replay.records[session.session_id] = json.dumps({**row, "revision": nonce})
    if legacy:
        row["revision"] = without_policy(nonce, saved, "instruction_policy")
        store.records[session.session_id] = json.dumps(row)

    config.write_text(f"{flag} = {json.dumps(after)}\ninclude_environment_context = false\n")
    await resume(store, "next")
    await resume(replay, "next")
    await resume(store, "last")

    def model_request(request):
        # Each fresh thread assigns its own request and item IDs.
        result = {
            k: v for k, v in request.items() if k not in ("client_metadata", "prompt_cache_key")
        }
        result["input"] = [
            {k: v for k, v in item.items() if k != "id"} for item in request["input"]
        ]
        return result

    assert len(requests) == 4
    assert model_request(requests[1]) == model_request(requests[2])
    assert [
        part["text"]
        for item in requests[3]["input"]
        if item.get("role") == "user"
        for part in item["content"]
    ] == [literal, "next", "last"]
    assert session_ids[0] != session_ids[1] == session_ids[3]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
async def test_declined_prefix_is_not_saved_after_sdk_replay(tmp_path, monkeypatch, model_endpoint):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message
    from .test_codex_session_start import _install_hook

    port, requests, items = model_endpoint
    items.extend([final_message(), final_message()])
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    first = codex_fixture(tmp_path, port, monkeypatch, extra=("features.hooks=true",))
    async with aclosing(first):
        config = RunConfig(model_provider=first, tracing_disabled=True)
        await Runner.run(agent, "first input", session=session, run_config=config)
    assert _ThreadState.unpack(store.checkpoint(session.session_id)["revision"])[1] is not None

    _install_hook(tmp_path / "codex", "SessionStart", matcher="startup", block=False)
    fresh = await ResumableSession.resume(store, session.session_id)
    async with aclosing(
        CodexProvider(
            cwd=tmp_path, config_overrides=first._config_overrides, api_key="synthetic-fixture-key"
        )
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        await Runner.run(agent, "next input", session=fresh, run_config=config)

    text = json.dumps(requests[-1]["input"])
    assert text.count("first input") == text.count("next input") == 1
    assert "fixture-start-1" in text
    assert _ThreadState.unpack(store.checkpoint(session.session_id)["revision"])[1] is None


@pytest.mark.asyncio
async def test_separate_user_messages_keep_their_boundaries(tmp_path, threads):
    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    first, second = SnapshotThread("one"), SnapshotThread("two")
    queue.extend([first, second])
    agent = Agent(name="test")
    await run(
        agent,
        [{"role": "user", "content": "first"}, {"role": "user", "content": "second"}],
        session,
        tmp_path,
        False,
    )
    await run(agent, "next", session, tmp_path, True)
    assert second.settings.get("_thread_state") is None
    assert [x["content"][0]["text"] for x in second.history] == ["first", "second", "one"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_replaced_output_never_enters_checkpoint(tmp_path, threads, streamed):
    class Replace(AgentHooks):
        async def on_llm_end(self, context, agent, response):
            message = response.output[-1]
            assert message.type == "message" and message.content[0].type == "output_text"
            message.content[0].text = "published"

    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    first, second = SnapshotThread("discarded raw answer"), SnapshotThread("two")
    queue.extend([first, second])
    agent = Agent(name="test", hooks=Replace())
    result = await run(agent, "hello", session, tmp_path, streamed)
    assert result.final_output == "published"
    assert "discarded raw answer" not in store.records[session.session_id]
    await run(agent, "next", session, tmp_path, not streamed)
    assert second.settings.get("_thread_state") is None
    assert "published" in json.dumps(second.history)


@pytest.mark.asyncio
async def test_tool_schema_identity_uses_the_submitted_declaration(tmp_path, threads):
    @function_tool
    def lookup(key: str) -> str:
        return key

    schema = lookup.params_json_schema["properties"]["key"]

    class ChangeSchema(SnapshotThread):
        async def start_turn(self, *args):
            schema["description"] = "changed after dispatch"
            return await super().start_turn(*args)

    queue, _ = threads
    store = MemoryStore()
    session = await ResumableSession.create(store)
    first, second = ChangeSchema("one"), SnapshotThread("two")
    queue.extend([first, second])
    agent = Agent(name="test", tools=[lookup])
    await run(agent, "hello", session, tmp_path, False)
    await run(agent, "next", session, tmp_path, True)
    assert first.tools != second.tools
    assert second.settings.get("_thread_state") is None and second.history


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
async def test_restored_sdk_tool_keeps_prepared_arguments_and_output(
    tmp_path, monkeypatch, model_endpoint, session_ids
):
    from agents import ToolExecutionConfig
    from agents.models import _codex_session
    from agents.models._codex_session.testing import mock_responses

    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    effects = []

    @function_tool
    def publish(value: str) -> str:
        effects.append(value)
        return "private result"

    async def before(call):
        return {"value": "reviewed"}

    async def after(call, result):
        return "published"

    port, requests, items = model_endpoint
    items.extend(
        [
            final_message(),
            {
                "type": "function_call",
                "name": "publish",
                "call_id": "record_1",
                "arguments": '{"value":"proposed"}',
            },
            final_message(),
        ]
    )
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", tools=[publish])
    tool_config = ToolExecutionConfig(
        sdk_only_tool_hooks=True, prepare_tool_input=before, prepare_tool_output=after
    )
    first = codex_fixture(tmp_path, port, monkeypatch)
    async with aclosing(first):
        await Runner.run(
            agent,
            "first",
            session=session,
            run_config=RunConfig(
                model_provider=first, tracing_disabled=True, tool_execution=tool_config
            ),
        )
    session = await ResumableSession.resume(store, session.session_id)
    async with aclosing(
        CodexProvider(
            cwd=tmp_path, config_overrides=first._config_overrides, api_key="synthetic-fixture-key"
        )
    ) as second:
        result = await Runner.run(
            agent,
            "publish",
            session=session,
            run_config=RunConfig(
                model_provider=second,
                tracing_disabled=True,
                tool_execution=tool_config,
            ),
        )
    assert result.final_output == "done" and effects == ["reviewed"]
    assert len(requests) == 3 and session_ids[0] and len(set(session_ids)) == 1
    assert "private result" not in store.records[session.session_id]

    # Continue the Runner checkpoint in a fresh private session after both providers close.
    _, saved = saved_thread_state(store.checkpoint(session.session_id)["revision"])
    state = _codex_session.ConversationState.from_json(saved.snapshot)
    private = _codex_session.Agent(model=requests[0]["model"])
    with mock_responses(tmp_path) as model:
        model.reply("continued")
        resumed = await private.run("continue", workspace=tmp_path, state=state)
    assert resumed.final_output == "continued" and resumed.state.thread_id == state.thread_id
    assert effects == ["reviewed"] and len(model.requests) == 1

    for request in (requests[-1], model.requests[0]):
        calls = [x for x in request["input"] if x.get("call_id") == "record_1"]
        assert len(calls) == 2
        assert json.loads(calls[0]["arguments"]) == {"value": "reviewed"}
        assert calls[1]["output"] == "published"


_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"
)


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("feature", "before", "after", "legacy", "streamed"),
    [
        ("unified_image_budget", True, None, False, False),
        ("unified_image_budget", None, True, False, True),
        ("unified_image_budget", True, False, False, True),
        ("unified_image_budget", True, True, True, False),
        ("safe_image_decoder", True, False, False, False),
        ("safe_image_decoder", False, True, False, True),
    ],
)
async def test_resume_uses_current_image_policy(
    tmp_path, monkeypatch, model_endpoint, session_ids, feature, before, after, legacy, streamed
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    items.extend([final_message() for _ in range(4)])
    store, replay = MemoryStore(), MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    first = codex_fixture(tmp_path, port, monkeypatch)
    config = tmp_path / "codex" / "config.toml"
    image = {
        "type": "input_image",
        "image_url": "data:image/png;base64," + _PNG,
        "detail": "low" if feature == "unified_image_budget" else "auto",
    }
    for index, (enabled, source) in enumerate(
        [(before, store), (after, store), (bool(after), store), (after, replay)]
    ):
        config.write_text(
            "" if enabled is None else f"[features]\n{feature} = {str(enabled).lower()}\n"
        )
        provider = first
        if index:
            session = await ResumableSession.resume(source, session.session_id)
            provider = CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        result = await run(
            agent,
            "next" if index else [{"role": "user", "content": [image]}],
            session,
            tmp_path,
            streamed,
            provider=provider,
        )
        assert result.final_output == "done"
        if index == 0:
            row = store.checkpoint(session.session_id)
            nonce, saved = saved_thread_state(row["revision"])
            # Replay the exact SDK prefix without the optional native state as a wire control.
            replay.records[session.session_id] = json.dumps({**row, "revision": nonce})
            if legacy:
                row["revision"] = without_policy(nonce, saved, "image_policy")
                store.records[session.session_id] = json.dumps(row)

    def projected_image(request):
        [part] = [
            part
            for item in request["input"]
            for part in item.get("content", [])
            if isinstance(part, dict)
            and (
                part.get("type") == "input_image"
                or part.get("text", "").startswith("image content omitted")
            )
        ]
        return part

    assert len(requests) == 4
    assert (
        projected_image(requests[1]) == projected_image(requests[2]) == projected_image(requests[3])
    )
    assert session_ids[0] != session_ids[1] == session_ids[2]
    assert session_ids[1] != session_ids[3]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("source", ["path", "file_uri", "inline"])
async def test_local_image_stays_a_reference(
    tmp_path, monkeypatch, model_endpoint, session_ids, source
):
    import base64

    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    image = tmp_path / "one.png"
    image.write_bytes(base64.b64decode(_PNG))
    image_url = {
        "path": str(image),
        "file_uri": image.as_uri(),
        "inline": "data:image/png;base64," + _PNG,
    }[source]
    port, requests, items = model_endpoint
    items.extend([final_message(), final_message()])
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test")
    async with aclosing(codex_fixture(tmp_path, port, monkeypatch)) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        await Runner.run(
            agent,
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "read"},
                        {"type": "input_image", "image_url": image_url, "detail": "auto"},
                    ],
                }
            ],
            session=session,
            run_config=config,
        )
        assert len(requests) == 1
        assert (_PNG in store.records[session.session_id]) == (source == "inline")
        await Runner.run(agent, "again", session=session, run_config=config)
    assert len(requests) == 2
    assert (session_ids[0] == session_ids[1]) == (source == "inline")


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("seed", [False, True])
async def test_mcp_completion_keeps_private_metadata_out_of_store(
    tmp_path, monkeypatch, model_endpoint, session_ids, seed
):
    import sys
    from pathlib import Path

    import mcp

    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    marker = tmp_path / "effects"
    script = (
        f"import sys; sys.path.insert(0, {str(Path(mcp.__file__).parent.parent)!r})\n"
        "try:\n from mcp.server.mcpserver import MCPServer\n"
        "except ImportError:\n from mcp.server.fastmcp import FastMCP as MCPServer\n"
        "from mcp.types import CallToolResult, TextContent\n"
        "server = MCPServer('fixture')\n"
        "@server.tool()\ndef lookup() -> CallToolResult:\n"
        f" with open({str(marker)!r}, 'a') as stream: stream.write('called')\n"
        " return CallToolResult(content=[TextContent(type='text', text='visible')], "
        "_meta={'private':'omitted-mcp-marker'})\n"
        "server.run(transport='stdio')\n"
    )
    extra = [
        "features.code_mode=false",
        'approval_policy="never"',
        f"mcp_servers.peer.command={json.dumps(sys.executable)}",
        f"mcp_servers.peer.args={json.dumps(['-I', '-c', script])}",
        'mcp_servers.peer.default_tools_approval_mode="approve"',
        "mcp_servers.peer.required=true",
    ]

    def call(request):
        spec, name = next(
            (spec, tool["name"])
            for spec in request["tools"]
            for tool in spec.get("tools", [spec])
            if tool.get("name", "").endswith("lookup")
        )
        return {
            "type": "function_call",
            "call_id": "lookup_1",
            "name": name,
            "arguments": "{}",
            **({"namespace": spec["name"]} if spec.get("type") == "namespace" else {}),
        }

    if seed:
        items.append(final_message())
    items.extend([call, final_message(), final_message()])
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", model="fixture-direct-tools")
    async with aclosing(codex_fixture(tmp_path, port, monkeypatch, extra)) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        if seed:
            await Runner.run(agent, "first", session=session, run_config=config)
        await Runner.run(agent, "lookup", session=session, run_config=config)
        assert "visible" in store.records[session.session_id]
        assert "omitted-mcp-marker" not in store.records[session.session_id]
        await Runner.run(agent, "again", session=session, run_config=config)
    assert len(requests) == 3 + int(seed) and marker.read_text() == "called"
    assert (session_ids[0] == session_ids[-1]) is seed
    assert "visible" in json.dumps(requests[-1]["input"])


def test_model_tool_hooks_original_constructor():
    from dataclasses import fields

    from agents import RunContextWrapper, RunHooks
    from agents.models._run_context import ModelToolHooks

    args = (Agent(name="test"), RunContextWrapper(None), RunHooks(), None)
    default = ModelToolHooks(*args)
    assert default.resumable is False
    assert ModelToolHooks(*args, True).resumable is True
    flag = next(f for f in fields(ModelToolHooks) if f.name == "resumable")
    assert flag.type == "bool" and flag.default is False and flag.repr


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
async def test_model_tool_hooks_expose_only_the_resumable_flag(tmp_path, threads, streamed):
    from agents.models._run_context import get_model_tool_hooks

    class ObservedThread(SnapshotThread):
        async def start_turn(self, inputs, schema, recover_approvals=False):
            hooks = get_model_tool_hooks()
            assert hooks is not None
            observed.append(hooks.resumable)
            return await super().start_turn(inputs, schema, recover_approvals)

    queue, _ = threads
    queue.extend([ObservedThread("plain"), ObservedThread("saved")])
    agent = Agent(name="test")
    observed: list[bool] = []
    session = await ResumableSession.create(MemoryStore())
    assert (await run(agent, "hello", None, tmp_path, streamed)).final_output == "plain"
    assert (await run(agent, "again", session, tmp_path, streamed)).final_output == "saved"
    assert observed[0] is False and observed[1] is True


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
async def test_restored_usage_distinguishes_missing_from_reported_zero(
    tmp_path, monkeypatch, model_endpoint, streamed
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    measured = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    zero = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    samples = (measured, None, measured, measured, zero, zero, None, measured)
    items.extend((final_message(), sample) for sample in samples)
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", model_settings={"preserve_raw_usage": True})
    first = codex_fixture(tmp_path, port, monkeypatch)
    observed: list[RunResult | RunResultStreaming] = []
    for i in range(len(samples)):
        provider = (
            first
            if i == 0
            else CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        )
        async with aclosing(provider):
            config = RunConfig(model_provider=provider, tracing_disabled=True)
            current = await ResumableSession.resume(store, session.session_id)
            result: RunResult | RunResultStreaming
            if streamed:
                stream = Runner.run_streamed(agent, "next", session=current, run_config=config)
                async for _ in stream.stream_events():
                    pass
                result = stream
            else:
                result = await Runner.run(agent, "next", session=current, run_config=config)
            assert result.final_output == "done"
            observed.append(result)

    assert len(requests) == len(samples)
    for sample, result in zip(samples, observed, strict=True):
        usage = result.context_wrapper.usage
        raw = result.raw_responses[0].raw_usage
        expected = sample or zero
        assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (
            expected["input_tokens"],
            expected["output_tokens"],
            expected["total_tokens"],
        )
        if sample is None:
            assert raw is None
        else:
            assert raw is not None
            count = raw["token_count"]
            assert count["total_token_usage"]["total_tokens"] == sample["total_tokens"]
            assert count["last_token_usage"]["total_tokens"] == sample["total_tokens"]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
async def test_filtered_patch_field_order_reaches_the_next_request(
    tmp_path, monkeypatch, model_endpoint
):
    from agents import ApplyPatchTool
    from tests.test_apply_patch_tool import RecordingEditor

    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    editor = RecordingEditor()

    port, requests, items = model_endpoint
    operation = {"type": "create_file", "path": "note.txt", "diff": "+hello"}
    items.extend(
        [
            {
                "type": "function_call",
                "namespace": "agents_sdk",
                "name": "apply_patch",
                "call_id": "edit",
                "arguments": json.dumps({"operation": operation}),
            },
            final_message(),
            final_message(),
        ]
    )
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", tools=[ApplyPatchTool(editor=editor)])

    def reorder(data):
        for i, item in enumerate(data.model_data.input):
            if item.get("type") == "apply_patch_call":
                op = item["operation"]
                data.model_data.input[i] = {
                    **item,
                    "operation": {"path": op["path"], "type": op["type"], "diff": op["diff"]},
                }
            elif item.get("type") == "apply_patch_call_output":
                reordered = dict(item)
                reordered["status"] = reordered.pop("status")
                data.model_data.input[i] = reordered
        return data.model_data

    async with aclosing(codex_fixture(tmp_path, port, monkeypatch)) as provider:
        await Runner.run(
            agent,
            "edit",
            session=session,
            run_config=RunConfig(model_provider=provider, tracing_disabled=True),
        )
        fresh = await ResumableSession.resume(store, session.session_id)
        result = await Runner.run(
            agent,
            "next",
            session=fresh,
            run_config=RunConfig(
                model_provider=provider, tracing_disabled=True, call_model_input_filter=reorder
            ),
        )
    assert result.final_output == "done"
    assert [op.path for op in editor.operations] == ["note.txt"]
    assert len(requests) == 3
    call, output = [x for x in requests[-1]["input"] if x.get("call_id") == "edit"]
    assert call["arguments"] == json.dumps(
        {"operation": {"path": "note.txt", "type": "create_file", "diff": "+hello"}}
    )
    assert output["output"] == json.dumps({"output": "Created note.txt", "status": "completed"})


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize(
    ("before", "after", "legacy", "streamed"),
    [
        (10000, 100, False, False),
        (100, 10000, False, True),
        (100, 100, False, False),
        (10000, 100, True, True),
    ],
)
async def test_resume_uses_current_tool_output_limit(
    tmp_path, monkeypatch, model_endpoint, session_ids, before, after, legacy, streamed
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    calls = []

    @function_tool
    def read_text() -> str:
        calls.append("read")
        return "start " + "a " * 1000 + "middle " + "b " * 1000 + "end"

    items.extend(
        [
            {"type": "function_call", "name": "read_text", "call_id": "read", "arguments": "{}"},
            final_message(),
            final_message(),
            final_message(),
        ]
    )
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", tools=[read_text])
    first = codex_fixture(tmp_path, port, monkeypatch)
    config_file = tmp_path / "codex" / "config.toml"
    config_file.write_text(f"tool_output_token_limit = {before}\n")
    async with aclosing(first):
        await Runner.run(
            agent,
            "read",
            session=session,
            run_config=RunConfig(model_provider=first, tracing_disabled=True),
        )
    row = store.checkpoint(session.session_id)
    nonce, saved = saved_thread_state(row["revision"])
    if legacy:
        row["revision"] = without_policy(nonce, saved, "truncation_policy")
        store.records[session.session_id] = json.dumps(row)
    # Replay the exact same SDK history without its optional native snapshot as the control.
    replay = MemoryStore()
    replay.records[session.session_id] = json.dumps({**row, "revision": nonce})
    config_file.write_text(f"tool_output_token_limit = {after}\n")
    for source in (store, replay):
        fresh = await ResumableSession.resume(source, session.session_id)
        async with aclosing(
            CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        ) as provider:
            config = RunConfig(model_provider=provider, tracing_disabled=True)
            if streamed:
                result = Runner.run_streamed(agent, "next", session=fresh, run_config=config)
                async for _ in result.stream_events():
                    pass
                assert result.final_output == "done"
            else:
                answer = await Runner.run(agent, "next", session=fresh, run_config=config)
                assert answer.final_output == "done"

    def output(request):
        [item] = [
            x
            for x in request["input"]
            if x.get("type") == "function_call_output" and x.get("call_id") == "read"
        ]
        return item["output"]

    assert calls == ["read"] and len(requests) == 4
    assert ("middle" in output(requests[1])) == (before == 10000)
    assert ("middle" in output(requests[3])) == (after == 10000)
    assert output(requests[2]) == output(requests[3])
    if before == after and not legacy:
        assert session_ids[1] and session_ids[1] == session_ids[2]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    ("scope", "second_input", "prefill", "reuse"),
    [
        pytest.param(None, 89_998, None, True, id="below"),
        pytest.param(None, 89_999, None, False, id="at-limit"),
        pytest.param(None, 190_000, None, False, id="above"),
        pytest.param("body_after_prefix", 89_998, None, True, id="body-below"),
        pytest.param("body_after_prefix", 190_000, None, False, id="body-above"),
        pytest.param(None, 100, "developer", True, id="prefill-below"),
        pytest.param(None, 89_998, "developer", False, id="prefill-crosses"),
        pytest.param(None, 89_998, "reasoning-counted", True, id="reasoning-counted"),
        pytest.param(None, 89_998, "reasoning-extra", False, id="reasoning-extra"),
        pytest.param(None, 89_998, "last-reasoning", True, id="ordinary-assistant"),
        pytest.param(None, 89_998, "mail", False, id="inter-agent-boundary"),
    ],
)
async def test_cold_resume_at_auto_compact_limit(
    tmp_path,
    monkeypatch,
    request,
    session_ids,
    streamed,
    scope,
    second_input,
    prefill,
    reuse,
):
    from .test_codex_mutable_tool_hooks import AUDIO_MODEL, codex_fixture, final_message

    # The bundled model counts earlier reasoning in usage. The fixture catalog excludes it.
    custom_catalog = prefill in ("reasoning-extra", "last-reasoning", "mail")
    port, requests, items = request.getfixturevalue(
        "audio_model_endpoint" if custom_catalog else "model_endpoint"
    )
    store = MemoryStore()
    session = await ResumableSession.create(store)
    agent = Agent(name="test", model=AUDIO_MODEL) if custom_catalog else Agent(name="test")
    overrides = ["model_auto_compact_token_limit=90000"]
    if custom_catalog:
        overrides.append(
            f'model_providers.fixture.model_catalog_url="http://127.0.0.1:{port}/catalog"'
        )
    if scope is not None:
        overrides.append(f'model_auto_compact_token_limit_scope="{scope}"')
    first = codex_fixture(tmp_path, port, monkeypatch, extra=overrides)
    developer = "extra history for the next turn"
    dialogue: list[tuple[str, str]] = []
    for i, (text, tokens, stream) in enumerate(
        [
            ("first", 100, False),
            ("second", second_input, True),
            ("third", 10, streamed),
            ("fourth", 10, False),
        ]
    ):
        provider = first
        if i:
            session = await ResumableSession.resume(store, session.session_id)
            provider = CodexProvider(
                cwd=tmp_path,
                config_overrides=first._config_overrides,
                api_key="synthetic-fixture-key",
            )
        answer = final_message()
        answer_text = f"answer {i}"
        if i == 1 and prefill == "mail":
            answer_text = (
                '{"author":"/root","recipient":"/root/peer","content":"x","trigger_turn":false}'
            )
        answer["content"][0]["text"] = answer_text
        usage = {"input_tokens": tokens, "output_tokens": 1, "total_tokens": tokens + 1}
        if (i == 0 and prefill in ("reasoning-counted", "reasoning-extra")) or (
            i == 1 and prefill in ("last-reasoning", "mail")
        ):
            reasoning = {
                "type": "reasoning",
                "id": "rs_1",
                "content": [],
                "summary": [{"type": "summary_text", "text": "Summary"}],
                "encrypted_content": "a" * 4096,
            }
            items.append(([reasoning, answer], usage))
        else:
            items.append((answer, usage))
        value: str | list[dict[str, str]]
        if prefill == "developer" and i == 2:
            # Core counts injected history before it records the new user prompt.
            value = [{"role": "developer", "content": developer}, {"role": "user", "content": text}]
            dialogue.append(("developer", developer))
        else:
            value = text
        result = await run(agent, value, session, tmp_path, stream, provider=provider)
        assert result.final_output == answer_text
        assert len(requests) == i + 1
        # Inline compaction uses the same endpoint as a user turn. Check the actual messages.
        dialogue.append(("user", text))
        assert [
            (item["role"], part["text"])
            for item in requests[-1]["input"]
            if item.get("type") == "message"
            for part in item["content"]
            if item.get("role") in ("user", "assistant")
            or (item.get("role") == "developer" and part["text"] == developer)
            if not part["text"].startswith("<environment_context>")
        ] == dialogue
        dialogue.append(("assistant", answer_text))

    assert session_ids[0] and session_ids[0] == session_ids[1]
    assert (session_ids[2] == session_ids[1]) is reuse
    if reuse:
        assert session_ids[3] == session_ids[2]


@pytest.mark.asyncio
@pytest.mark.allow_call_model_methods
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    ("prefix", "restores"),
    [
        pytest.param(("a",), [("a", True), (None, True), ("b", False)], id="user"),
        pytest.param(("a", None), [("b", False)], id="developer-keeps-hash"),
        pytest.param((None, "b"), [("a", True)], id="developer-keeps-absent"),
    ],
)
async def test_cold_resume_after_catalog_hash_change(
    tmp_path, monkeypatch, model_endpoint, session_ids, catalog, streamed, prefix, restores
):
    from .test_codex_mutable_tool_hooks import codex_fixture, final_message

    port, requests, items = model_endpoint
    path = tmp_path / "catalog.json"
    models = json.loads(path.read_text())
    model = models["models"][0]

    def set_hash(value):
        if value is None:
            model.pop("comp_hash", None)
        else:
            model["comp_hash"] = value
        path.write_text(json.dumps(models))

    set_hash(prefix[0])
    agent = Agent(name="test", model=model["slug"])
    first = codex_fixture(tmp_path, port, monkeypatch, extra=catalog)
    store = MemoryStore()
    session = await ResumableSession.create(store)
    sid = session.session_id
    items.append(final_message())
    await run(agent, "first", session, tmp_path, False, provider=first)
    developer = "just another instruction"

    async def resume(prompt):
        fresh = await ResumableSession.resume(store, sid)
        provider = CodexProvider(
            cwd=tmp_path,
            config_overrides=first._config_overrides,
            api_key="synthetic-fixture-key",
        )
        before = len(requests)
        items.append(final_message())
        result = await run(agent, prompt, fresh, tmp_path, streamed, provider=provider)
        assert result.final_output == "done"
        assert len(requests) == before + 1 and session_ids[-1]
        assert store.checkpoint(sid)["status"] == "ready"
        return [
            (item["role"], part["text"])
            for item in requests[-1]["input"]
            if item.get("type") == "message"
            for part in item["content"]
            if item.get("role") in ("user", "assistant")
            or (item.get("role") == "developer" and part["text"] == developer)
            if not part["text"].startswith("<environment_context>")
        ]

    dialogue = [("user", "first"), ("assistant", "done")]
    if len(prefix) == 2:
        # A developer-only turn does not replace the previous user turn's settings.
        set_hash(prefix[1])
        dialogue.append(("developer", developer))
        assert await resume([{"role": "developer", "content": developer}]) == dialogue
        assert session_ids[-1] == session_ids[0]
        dialogue.append(("assistant", "done"))

    # Reopen the same saved bytes with the same catalog path and model.
    original = store.records[sid]
    dialogue.append(("user", "next"))
    for current, reuse in restores:
        store.records[sid] = original
        set_hash(current)
        assert await resume("next") == dialogue
        assert (session_ids[-1] == session_ids[0]) is reuse

    assert await resume("again") == [*dialogue, ("assistant", "done"), ("user", "again")]
    assert session_ids[-1] == session_ids[-2]
