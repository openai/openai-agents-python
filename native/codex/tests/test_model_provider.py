import asyncio
import os
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import HTTPServer
from threading import Barrier, Thread

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    Engine,
    InMemorySessionStorage,
    ModelProvider,
    RunError,
    Runner,
    Session,
)
from openai_agents.codex.testing import MockModel, _handler


@contextmanager
def provider_server(key: str, barrier: Barrier | None = None) -> Iterator[tuple]:
    # This server records authentication and controls concurrent requests, which
    # the public scripted model's process-wide environment helper cannot do.
    model = MockModel()
    headers = []
    base_handler = _handler(model)

    class Handler(base_handler):
        def do_POST(self) -> None:
            headers.append(
                (
                    self.headers.get("Authorization"),
                    self.headers.get("OpenAI-Organization"),
                    self.headers.get("OpenAI-Project"),
                )
            )
            if barrier is not None and len(headers) == 1:
                barrier.wait(timeout=10)
            super().do_POST()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield (
                ModelProvider(base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key=key),
                model,
                headers,
            )
        finally:
            server.shutdown()
            thread.join()
    model.assert_finished()


def test_concurrent_providers_keep_their_keys_and_ignore_ambient_routing(mock_model, monkeypatch):
    monkeypatch.setenv("OPENAI_ORGANIZATION", "default-org")
    monkeypatch.setenv("OPENAI_PROJECT", "default-project")
    barrier = Barrier(2)
    with (
        provider_server("synthetic-left", barrier) as (left_provider, left_model, left_headers),
        provider_server("synthetic-right", barrier) as (right_provider, right_model, right_headers),
    ):
        left_model.reply("Left answer.")
        right_model.reply("Right answer.")
        right_model.reply("Right continuation.")
        environment = dict(os.environ)

        async def chat():
            agent = Agent(model="offline-test")
            async with (
                agent.session(provider=left_provider) as left,
                agent.session(provider=right_provider) as right,
            ):
                first, second = await asyncio.gather(left.run("Left."), right.run("Right."))
                assert first.output_text == "Left answer."
                assert second.output_text == "Right answer."
                await left.close()
                assert (await right.run("Continue.")).output_text == "Right continuation."
                for session in (left, right):
                    state = session.snapshot()
                    assert state["version"] == state["sdk_settings"]["version"] == 6
                    saved = state.to_json()
                    for secret in (
                        left_provider.api_key,
                        right_provider.api_key,
                        left_provider.base_url,
                        right_provider.base_url,
                    ):
                        assert secret not in saved
            assert dict(os.environ) == environment

        asyncio.run(asyncio.wait_for(chat(), timeout=30))
        assert left_headers == [("Bearer synthetic-left", None, None)]
        assert right_headers == [("Bearer synthetic-right", None, None)] * 2
        assert not mock_model.requests


def test_provider_restore_requires_fresh_binding_for_raw_and_stored_state(mock_model):
    with (
        provider_server("synthetic-original") as (original, first_model, first_headers),
        provider_server("synthetic-fresh") as (fresh, next_model, next_headers),
    ):
        first_model.reply("Original.")
        next_model.reply("Raw restore.")
        next_model.reply("Stored restore.")

        async def chat():
            agent = Agent(model="offline-test")
            storage = InMemorySessionStorage()
            async with agent.session(provider=original, storage=storage) as session:
                await session.run("Start.")
                snapshot = ConversationState.from_json(session.snapshot().to_json())
                identity = session.id
            for candidate in (
                agent.session(state=snapshot),
                agent.session(storage=storage, session_id=identity),
                Session.resume(identity, storage=storage),
            ):
                with pytest.raises(RunError, match="Supply provider=") as error:
                    async with candidate:
                        pytest.fail("A missing provider must fail during session entry")
                assert error.value.code == "session_bindings_required"
            assert not next_model.requests
            raw = await agent.run(
                "Continue raw.",
                state=snapshot,
                provider=fresh,
            )
            assert raw.output_text == "Raw restore."
            async with Session.resume(identity, storage=storage, provider=fresh) as restored:
                assert (await restored.run("Continue stored.")).output_text == "Stored restore."
            assert snapshot["version"] == 6
            assert original.api_key not in snapshot.to_json()
            assert fresh.api_key not in snapshot.to_json()

        asyncio.run(asyncio.wait_for(chat(), timeout=30))
        assert first_headers == [("Bearer synthetic-original", None, None)]
        assert next_headers == [("Bearer synthetic-fresh", None, None)] * 2
        assert not mock_model.requests


@pytest.mark.parametrize("caller", ["agent", "runner", "engine"])
def test_provider_reaches_standard_one_turn_callers(mock_model, caller):
    with provider_server("synthetic-caller") as (provider, model, headers):
        model.reply("Custom endpoint.")

        async def chat():
            agent = Agent(model="offline-test")
            if caller == "engine":
                async with Engine() as engine:
                    return await engine.run(agent, "Hello.", provider=provider)
            if caller == "runner":
                return await Runner.run(agent, "Hello.", provider=provider)
            return await agent.run("Hello.", provider=provider)

        assert asyncio.run(chat()).output_text == "Custom endpoint."
        assert headers == [("Bearer synthetic-caller", None, None)]
        assert not mock_model.requests


def test_agent_tool_uses_its_calling_sessions_provider(mock_model):
    child = Agent(model="offline-test")
    tool = child.as_tool("specialist", "Ask a specialist.")
    manager = Agent(model="offline-test", tools=[tool])
    with (
        provider_server("synthetic-left") as (left, first, left_headers),
        provider_server("synthetic-right") as (right, second, right_headers),
    ):
        for model, tag in ((first, "left"), (second, "right")):
            model.call("specialist", {"input": f"Question for {tag}."})
            model.reply(f"Answer from {tag}.")
            model.reply(f"Done with {tag}.")

        async def run():
            async with manager.session(provider=left) as a, manager.session(provider=right) as b:
                results = await asyncio.gather(a.run("Delegate."), b.run("Delegate."))
                assert [r.output_text for r in results] == ["Done with left.", "Done with right."]

        asyncio.run(asyncio.wait_for(run(), timeout=30))
        for model, headers, tag in (
            (first, left_headers, "left"),
            (second, right_headers, "right"),
        ):
            assert headers == [(f"Bearer synthetic-{tag}", None, None)] * 3
            assert f"Question for {tag}." in str(model.requests[1]["input"])
            assert f"Answer from {tag}." in str(model.requests[2]["input"])
        assert not mock_model.requests


def test_default_provider_keeps_environment_and_snapshot_behavior(mock_model, monkeypatch):
    async def chat():
        agent = Agent(model="offline-test")
        storage = InMemorySessionStorage()
        result = await agent.run("Hello.", storage=storage)
        assert result.state["version"] == result.state["sdk_settings"]["version"] == 4
        assert "provider" not in result.state["sdk_settings"]
        assert "provider_required" not in result.state["sdk_settings"]

    with provider_server("synthetic-default") as (provider, model, headers):
        monkeypatch.setenv("OPENAI_BASE_URL", provider.base_url)
        monkeypatch.setenv("OPENAI_API_KEY", provider.api_key)
        monkeypatch.setenv("OPENAI_ORGANIZATION", "default-org")
        monkeypatch.setenv("OPENAI_PROJECT", "default-project")
        model.reply("Default.")
        asyncio.run(chat())
        assert headers == [("Bearer synthetic-default", "default-org", "default-project")]
        assert not mock_model.requests


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/v1",
        "https://user:synthetic-secret@example.com/v1",
        "https://example.com/v1?key=synthetic-secret",
        "https://example.com/v1#synthetic-secret",
        "https://example.com:bad/v1",
        "https://example.com:0/v1",
        "https://example.com\x00/v1",
        "https://example.com\\private.example/v1",
        "not-a-url",
        "",
    ],
)
def test_provider_rejects_unsafe_urls_without_echoing_values(url):
    with pytest.raises(ValueError) as error:
        ModelProvider(base_url=url, api_key="synthetic-secret")
    assert "synthetic-secret" not in str(error.value)
    assert url not in str(error.value) or not url


@pytest.mark.parametrize("key", ["", " ", "synthetic\r\nsecret"])
def test_provider_requires_a_nonempty_single_line_key(key):
    with pytest.raises(ValueError, match="api_key"):
        ModelProvider(base_url="https://example.com/v1", api_key=key)


def test_provider_repr_hides_endpoint_and_credential():
    provider = ModelProvider(base_url="https://private.example/v1", api_key="synthetic-secret")
    assert repr(provider) == "ModelProvider()"
