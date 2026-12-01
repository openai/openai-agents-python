"""Provider configuration remains bound across ordinary and resumable calls."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import aclosing
from importlib.util import find_spec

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

replacement_endpoint = model_endpoint

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.allow_call_model_methods,
    pytest.mark.skipif(
        find_spec("agents.models._codex_native") is None,
        reason="Requires the embedded Codex extension.",
    ),
]


@pytest.fixture
def select_endpoint(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    def select(endpoint):
        (home / "config.toml").write_text(
            'model_provider = "fixture"\n'
            "[model_providers.fixture]\n"
            'name = "fixture"\n'
            f'base_url = "http://127.0.0.1:{endpoint}/v1"\n'
            'wire_api = "responses"\n'
            "requires_openai_auth = true\n"
            "supports_websockets = false\n"
            "request_max_retries = 0\n"
            "stream_max_retries = 0\n"
        )

    return select


def hold_response():
    loop = asyncio.get_running_loop()
    held = asyncio.Event()
    release = threading.Event()

    def respond(_request):
        loop.call_soon_threadsafe(held.set)
        assert release.wait(20)
        return final_message()

    return held, release, respond


@pytest.mark.parametrize(
    ("first_saved", "next_saved"), [(False, False), (True, True), (False, True), (True, False)]
)
async def test_provider_rejects_endpoint_change(
    tmp_path, select_endpoint, model_endpoint, replacement_endpoint, first_saved, next_saved
):
    port, requests, items = model_endpoint
    other_port, other_requests, other_items = replacement_endpoint
    select_endpoint(port)
    items.append(final_message())
    other_items.extend([final_message(), final_message()])
    agent = Agent(name="test")
    session = await ResumableSession.create(MemoryStore())
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        result = await Runner.run(
            agent, "first", session=session if first_saved else None, run_config=config
        )
        assert result.final_output == "done"
        select_endpoint(other_port)
        reason = None
        try:
            await Runner.run(
                agent, "second", session=session if next_saved else None, run_config=config
            )
        except RuntimeError as error:
            reason = str(error)
        assert (len(requests), len(other_requests)) == (1, 0)
        assert reason is not None and "create a new CodexProvider" in reason

    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as fresh:
        result = await Runner.run(
            agent, "new provider", run_config=RunConfig(model_provider=fresh, tracing_disabled=True)
        )
        assert result.final_output == "done"
    assert len(other_requests) == 1


async def test_overlapping_restores_keep_separate_live_threads(
    tmp_path, monkeypatch, model_endpoint, session_ids
):
    port, requests, items = model_endpoint
    agent = Agent(name="test")
    source = MemoryStore()
    seed = await ResumableSession.create(source)
    items.append(final_message())
    async with aclosing(codex_fixture(tmp_path, port, monkeypatch)) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        await Runner.run(agent, "seed", session=seed, run_config=config)
        saved = await source.load(seed.session_id)
        assert saved is not None

        async def restore():
            store = MemoryStore()
            assert await store.save(seed.session_id, saved, expected=None)
            return await ResumableSession.resume(store, seed.session_id)

        held, release, respond = hold_response()
        items.extend([respond, final_message()])
        first = asyncio.create_task(
            Runner.run(agent, "first branch", session=await restore(), run_config=config)
        )
        try:
            await asyncio.wait_for(held.wait(), 10)
            second = await asyncio.wait_for(
                Runner.run(agent, "second branch", session=await restore(), run_config=config), 10
            )
            assert second.final_output == "done"
            assert not first.done()
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 10)
        assert first.result().final_output == "done"

    assert len(requests) == 3
    assert session_ids[0] and session_ids == [session_ids[0]] * 3
    for request, own, other in [
        (requests[1], "first branch", "second branch"),
        (requests[2], "second branch", "first branch"),
    ]:
        text = json.dumps(request["input"])
        assert text.count(own) == 1
        assert other not in text


async def test_changed_config_revokes_a_live_snapshot_request(
    tmp_path, select_endpoint, model_endpoint, replacement_endpoint
):
    port, requests, items = model_endpoint
    other_port, other_requests, other_items = replacement_endpoint
    select_endpoint(port)
    held, release, respond = hold_response()
    items.append(respond)
    other_items.append(final_message())
    agent = Agent(name="test")
    session = await ResumableSession.create(MemoryStore())
    async with aclosing(CodexProvider(cwd=tmp_path, api_key="synthetic-fixture-key")) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        stream = Runner.run_streamed(agent, "held", session=session, run_config=config)

        async def consume():
            async for _ in stream.stream_events():
                pass

        first = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(held.wait(), 10)
            select_endpoint(other_port)
            with pytest.raises(RuntimeError, match="create a new CodexProvider"):
                await asyncio.wait_for(Runner.run(agent, "changed", run_config=config), 10)
            with pytest.raises(RuntimeError, match="Codex model turn failed"):
                await asyncio.wait_for(asyncio.shield(first), 10)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first, return_exceptions=True), 10)
    assert (len(requests), len(other_requests)) == (1, 0)
