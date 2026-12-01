"""Closing one public Runner root must leave unrelated work alone."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import aclosing

import pytest

from agents import Agent, ItemHelpers, RunConfig, Runner
from agents.models.codex import CodexChildren

from .test_codex_children import call, catalog as catalog, outputs, user_input
from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.allow_call_model_methods]


def _answer(text):
    message = final_message()
    message["content"][0]["text"] = text
    return message


def _held_reply(item):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def respond(_request):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(30)
        return item

    return entered, release, respond


async def _messages(stream):
    messages = []
    async for event in stream.stream_events():
        if event.type == "run_item_stream_event" and event.name == "message_output_created":
            messages.append(ItemHelpers.text_message_output(event.item))
    return messages


@pytest.mark.parametrize("cancel", [False, True], ids=["finish", "cancel"])
async def test_unrelated_root_survives_close_on_shared_manager(
    tmp_path, monkeypatch, model_endpoint, session_ids, cancel
):
    port, requests, items = model_endpoint
    plan = {
        "type": "function_call",
        "name": "update_plan",
        "call_id": "survivor_plan",
        "arguments": json.dumps({"plan": [{"step": "Keep working", "status": "in_progress"}]}),
    }
    started, advance, plan_reply = _held_reply(plan)
    other_held, other_release, other_reply = _held_reply(_answer("other answer"))
    held, release, survivor_reply = _held_reply(_answer("survivor answer"))
    items.extend([plan_reply, other_reply, survivor_reply])
    # Ordinary calls without a checkpoint or a child profile share the provider's manager.
    extra = ["tools.update_plan.enabled=true", "features.code_mode=false"]
    async with aclosing(codex_fixture(tmp_path, port, monkeypatch, extra)) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        agent = Agent(name="test")
        stream = Runner.run_streamed(agent, "surviving root", run_config=config)
        survivor = asyncio.create_task(_messages(stream))
        other = None
        try:
            await asyncio.wait_for(started.wait(), 10)
            other = asyncio.create_task(Runner.run(agent, "other root", run_config=config))
            await asyncio.wait_for(other_held.wait(), 10)
            # Emit the survivor's tool call and result while both roots have active readers.
            advance.set()
            await asyncio.wait_for(held.wait(), 10)
            if cancel:
                other.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(other, 10)
            else:
                other_release.set()
                assert (await asyncio.wait_for(other, 10)).final_output == "other answer"
            assert not survivor.done()
            release.set()
            assert await asyncio.wait_for(survivor, 10) == ["survivor answer"]
            assert stream.final_output == "survivor answer"
            assert [
                item["type"]
                for item in stream.to_input_list()
                if item.get("call_id") == "survivor_plan"
            ] == ["function_call", "function_call_output"]
        finally:
            advance.set()
            release.set()
            other_release.set()
            tasks = [survivor] if other is None else [survivor, other]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert len(requests) == 3
    assert all(session_ids) and session_ids[0] == session_ids[2] != session_ids[1]
    assert "plan updated" in outputs(requests[2])["survivor_plan"].lower()
    assert "other root" not in user_input(requests[0])
    assert "surviving root" not in user_input(requests[1])


async def test_unrelated_root_close_preserves_running_child(
    tmp_path, monkeypatch, model_endpoint, catalog
):
    port, requests, items = model_endpoint
    held, release, child_reply = _held_reply(_answer("child answer"))

    def respond(request):
        prompt = user_input(request)
        if "other root" in prompt:
            return _answer("other answer")
        if "surviving child" in prompt:
            return child_reply(request)
        receipts = outputs(request)
        if "spawn" not in receipts:
            return call("spawn_agent", "spawn", message="surviving child")
        if "wait" not in receipts:
            child_id = json.loads(receipts["spawn"])["agent_id"]
            return call("wait_agent", "wait", targets=[child_id], timeout_ms=10000)
        assert "child answer" in receipts["wait"]
        return _answer("parent answer")

    items.extend([respond] * 5)
    # The bounded child profile uses a separate native tree per root on the same provider.
    children = CodexChildren(max_delegation_attempts=1)
    async with aclosing(
        codex_fixture(tmp_path, port, monkeypatch, catalog, children=children)
    ) as provider:
        config = RunConfig(model_provider=provider, tracing_disabled=True)
        agent = Agent(name="test", model=provider.get_model("v1"))
        stream = Runner.run_streamed(agent, "surviving parent", run_config=config)
        survivor = asyncio.create_task(_messages(stream))
        try:
            await asyncio.wait_for(held.wait(), 10)
            other = await asyncio.wait_for(Runner.run(agent, "other root", run_config=config), 10)
            assert other.final_output == "other answer"
            assert not survivor.done()
            release.set()
            assert await asyncio.wait_for(survivor, 10) == ["parent answer"]
            assert stream.final_output == "parent answer"
        finally:
            release.set()
            if not survivor.done():
                survivor.cancel()
            await asyncio.gather(survivor, return_exceptions=True)

    assert len(requests) == 5
