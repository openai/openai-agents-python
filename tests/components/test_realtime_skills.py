from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agents import UserError
from agents.components import Plugin, Skill
from agents.decorators import tool
from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.model_events import RealtimeModelToolCallEvent
from agents.realtime.model_inputs import (
    RealtimeModelSendEvent,
    RealtimeModelSendSessionUpdate,
    RealtimeModelSendToolOutput,
)
from agents.realtime.openai_realtime import OpenAIRealtimeSIPModel, OpenAIRealtimeWebSocketModel
from agents.realtime.testing import RealtimeStep, ScriptedRealtimeModel

pytestmark = pytest.mark.asyncio

REFUND = Skill("status", description="Refund progress", markdown="old-marker")
DELIVERY = Plugin(
    "shipping", skills=(Skill("status", description="Delivery progress", markdown="new-marker"),)
)


def read(call_id: str, name: str = "status") -> RealtimeModelToolCallEvent:
    return RealtimeModelToolCallEvent(
        name="read_skill",
        arguments=json.dumps({"skill_name": name}),
        call_id=call_id,
        id="item_" + call_id,
    )


async def test_voice_catalog_switch_and_removal() -> None:
    model = ScriptedRealtimeModel(strict=False)

    async def instructions(ctx: Any, agent: RealtimeAgent[Any]) -> str:
        return agent.name

    target = RealtimeAgent(name="Shipping", plugins=[DELIVERY], instructions=instructions)
    source = RealtimeAgent(name="Returns", skills=[REFUND], handoffs=[target])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run(
        model_config={
            "initial_model_settings": {
                "instructions": "Help customers",
                "tools": [],
            }
        }
    ) as session:
        initial = model.connect_calls[0]["initial_model_settings"]
        assert initial["instructions"].startswith("Help customers\n")
        assert "Refund progress" in initial["instructions"]
        assert "old-marker" not in initial["instructions"]
        assert [t.name for t in initial["tools"]] == ["read_skill"]
        await model.emit(
            read("first"),
            RealtimeModelToolCallEvent(
                name="transfer_to_shipping", arguments="{}", call_id="route"
            ),
            read("second"),
        )
        first, update, _, second = model.sent_events
        assert isinstance(first, RealtimeModelSendToolOutput) and first.output == "old-marker"
        assert isinstance(update, RealtimeModelSendSessionUpdate)
        assert update.session_settings["instructions"].startswith("Shipping\n")
        assert "Refund progress" not in update.session_settings["instructions"]
        assert "Delivery progress" in update.session_settings["instructions"]
        assert isinstance(second, RealtimeModelSendToolOutput) and second.output == "new-marker"
        await session.update_agent(target.clone(plugins=[]))
        cleared = model.sent_events[-1]
        assert isinstance(cleared, RealtimeModelSendSessionUpdate)
        assert cleared.session_settings["instructions"] == "Shipping"
        assert not cleared.session_settings["tools"]
        await model.emit(read("after"))
        after = model.sent_events[-1]
        assert isinstance(after, RealtimeModelSendToolOutput) and "not found" in after.output


async def test_sip_payload_and_conflicting_override() -> None:
    voice = RealtimeAgent(name="Desk", skills=[REFUND], plugins=[DELIVERY])
    payload = await OpenAIRealtimeSIPModel.build_initial_session_payload(
        voice, overrides={"instructions": "Help", "tools": []}
    )
    assert payload.instructions and "standalone:status" in payload.instructions
    assert "shipping:status" in payload.instructions and "marker" not in payload.instructions
    assert [getattr(t, "name", None) for t in payload.tools or []] == ["read_skill"]

    @tool
    def read_skill() -> str:
        return "unrelated"

    model = ScriptedRealtimeModel()
    with pytest.raises(UserError, match="Duplicate"):
        async with await RealtimeRunner(voice, model=model).run(
            model_config={"initial_model_settings": {"tools": [read_skill]}}
        ):
            pytest.fail("A conflicting reader should prevent connection.")
    assert not model.connect_calls


@pytest.mark.parametrize("transition", ["update", "handoff", "close"])
async def test_inflight_reader_keeps_original_snapshot(transition: str) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    checks = 0

    async def enabled(ctx: Any, agent: Any) -> bool:
        nonlocal checks
        checks += 1
        if checks == 2:
            entered.set()
            await release.wait()
        return True

    @tool(is_enabled=enabled)
    def other() -> str:
        return "unused"

    target = RealtimeAgent(name="Shipping", plugins=[DELIVERY])
    source = RealtimeAgent(name="Returns", skills=[REFUND], tools=[other], handoffs=[target])
    model = ScriptedRealtimeModel(strict=False)
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        task = asyncio.create_task(session.on_event(read("old")))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if transition == "update":
                await session.update_agent(target)
            elif transition == "handoff":
                await model.emit(
                    RealtimeModelToolCallEvent(
                        name="transfer_to_shipping", arguments="{}", call_id="transfer"
                    )
                )
            else:
                await session.close()
        finally:
            release.set()
            await task
        if transition == "close":
            assert not model.sent_events
            return
        stale = model.sent_events[-1]
        assert isinstance(stale, RealtimeModelSendToolOutput)
        assert stale.tool_call.call_id == "old" and not stale.start_response
        assert "marker" not in stale.output
        await model.emit(read("new"))
        current = model.sent_events[-1]
        assert isinstance(current, RealtimeModelSendToolOutput)
        assert current.output == "new-marker" and current.start_response


async def test_retry_after_switch_does_not_replay_the_old_document() -> None:
    model = ScriptedRealtimeModel(
        [
            RealtimeStep(RealtimeModelSendToolOutput, error=RuntimeError("offline")),
            RealtimeStep(RealtimeModelSendSessionUpdate),
            RealtimeStep(RealtimeModelSendToolOutput),
        ]
    )
    source = RealtimeAgent(name="Returns", skills=[REFUND])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        with pytest.raises(RuntimeError):
            await session.on_event(read("retry"))
        await session.update_agent(RealtimeAgent(name="Shipping", plugins=[DELIVERY]))
        await session.on_event(read("retry"))
        output = model.sent_events[-1]
        assert isinstance(output, RealtimeModelSendToolOutput)
        assert "marker" not in output.output and not output.start_response
        model.assert_complete()


async def test_native_deferred_response_survives_only_for_current_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ScriptedRealtimeModel does not queue response.create behind a speaking turn.
    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()

    async def connect(options: Any) -> None:
        monkeypatch.setattr(model, "_websocket", socket)

    monkeypatch.setattr(model, "connect", connect)
    source = RealtimeAgent(name="Returns", skills=[REFUND])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        await model._mark_response_created("speaking")
        await session.on_event(read("old"))
        await session.update_agent(RealtimeAgent(name="Shipping", plugins=[DELIVERY]))
        await model._mark_response_done("speaking")
        await asyncio.gather(*model._response_create_tasks)
        assert [json.loads(call.args[0])["type"] for call in socket.send.await_args_list] == [
            "conversation.item.create",
            "session.update",
        ]
        await session.on_event(read("new"))
        await asyncio.gather(*model._response_create_tasks)
        assert json.loads(socket.send.await_args_list[-1].args[0])["type"] == "response.create"


@pytest.mark.parametrize("accepted", [False, True])
async def test_inline_read_observes_settled_update(accepted: bool) -> None:
    sent = asyncio.Event()

    class UpdatingModel(ScriptedRealtimeModel):
        # A normal script cannot mark a pending session update as definitively unsent.
        async def send_event(self, event: RealtimeModelSendEvent) -> None:
            if isinstance(event, RealtimeModelSendSessionUpdate):
                if not accepted:
                    self.mark_session_update_unsent(event)
                await self.emit(read("inline"))
                if not accepted:
                    raise RuntimeError("Rejected before send")
            await super().send_event(event)
            if isinstance(event, RealtimeModelSendToolOutput):
                sent.set()

    class Instructions:
        async def __call__(self, ctx: Any, agent: RealtimeAgent[Any]) -> str:
            return "Assist"

    model = UpdatingModel(strict=False)
    source = RealtimeAgent(name="Returns", skills=[REFUND], instructions=Instructions())
    target = RealtimeAgent(name="Shipping", plugins=[DELIVERY])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        settings = model.connect_calls[0]["initial_model_settings"]
        assert settings["instructions"].startswith("Assist\n")
        assert settings["instructions"].count("Refund progress") == 1
        assert "old-marker" not in settings["instructions"]
        assert [t.name for t in settings["tools"]] == ["read_skill"]
        if accepted:
            await asyncio.wait_for(session.update_agent(target), 3)
        else:
            with pytest.raises(RuntimeError, match="Rejected before send"):
                await asyncio.wait_for(session.update_agent(target), 3)
        await asyncio.wait_for(sent.wait(), 3)
        await model.emit(read("inline"))
        (result,) = [e for e in model.sent_events if isinstance(e, RealtimeModelSendToolOutput)]
        assert result.start_response is (not accepted)
        if accepted:
            assert "marker" not in result.output
        else:
            assert result.output == "old-marker"


async def test_automatic_turn_during_agent_update_preserves_the_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the native sequencer queues response.create while a server turn is speaking.
    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()
    updating, release = asyncio.Event(), asyncio.Event()
    frames: list[str] = []

    async def send(payload: str) -> None:
        frames.append(json.loads(payload)["type"])
        if frames[-1] == "session.update":
            updating.set()
            await release.wait()

    async def connect(options: Any) -> None:
        monkeypatch.setattr(model, "_websocket", socket)

    socket.send.side_effect = send
    monkeypatch.setattr(model, "connect", connect)
    source = RealtimeAgent(name="Returns", skills=[REFUND])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        await model._mark_response_created("speaking")
        await session.on_event(read("old"))
        update = asyncio.create_task(session.update_agent(RealtimeAgent(name="Shipping")))
        try:
            await asyncio.wait_for(updating.wait(), 3)
            await model._mark_response_done("speaking")
            # Let the reader woken by response.done reach the unsettled agent update.
            await asyncio.sleep(0)
            await model._mark_response_created("automatic")
        finally:
            release.set()
            await update
        await session.send_message("Where is my package?")
        assert "response.create" not in frames
        await model._mark_response_done("automatic")
        await asyncio.wait_for(asyncio.gather(*model._response_create_tasks), 3)
        assert frames == [
            "conversation.item.create",
            "session.update",
            "conversation.item.create",
            "response.create",
        ]


async def test_accepted_update_during_dynamic_startup_uses_new_catalog() -> None:
    resolving, resume = asyncio.Event(), asyncio.Event()

    async def initial(ctx: Any, agent: RealtimeAgent[Any]) -> str:
        resolving.set()
        await resume.wait()
        return "Returns"

    class EarlyUpdateModel(ScriptedRealtimeModel):
        # The scripted transport ordinarily rejects updates before connect.
        async def send_event(self, event: RealtimeModelSendEvent) -> None:
            if not self.connected and isinstance(event, RealtimeModelSendSessionUpdate):
                return
            await super().send_event(event)

    model = EarlyUpdateModel(strict=False)
    source = RealtimeAgent(name="Returns", skills=[REFUND], instructions=initial)
    session = await RealtimeRunner(source, model=model, config={"async_tool_calls": False}).run()
    entry = asyncio.create_task(session.enter())
    try:
        await asyncio.wait_for(resolving.wait(), 3)
        await session.update_agent(RealtimeAgent(name="Shipping", plugins=[DELIVERY]))
        resume.set()
        await entry
        initial_settings = model.connect_calls[0]["initial_model_settings"]
        assert "Delivery progress" in initial_settings["instructions"]
        assert "Refund progress" not in initial_settings["instructions"]
        await model.emit(read("after-entry"))
        result = model.sent_events[-1]
        assert isinstance(result, RealtimeModelSendToolOutput)
        assert result.output == "new-marker" and result.start_response
    finally:
        resume.set()
        await asyncio.gather(entry, return_exceptions=True)
        await session.close()


@pytest.mark.parametrize("switch", ["early", "pending", "late", "unsent", "new_input"])
async def test_queued_reader_preserves_guardrail_recovery(
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
) -> None:
    from agents import GuardrailFunctionOutput, OutputGuardrail
    from agents.realtime.model_events import (
        RealtimeModelOutputTextDeltaEvent,
        RealtimeModelTurnEndedEvent,
        RealtimeModelTurnStartedEvent,
    )

    # Only the native model applies the conditional-send check to guardrail feedback.
    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()

    async def connect(options: Any) -> None:
        monkeypatch.setattr(model, "_websocket", socket)

    def trip(ctx: Any, agent: Any, output: Any) -> GuardrailFunctionOutput:
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

    monkeypatch.setattr(model, "connect", connect)
    started, release = asyncio.Event(), asyncio.Event()
    submit = model._update_session_config

    async def update(settings: Any) -> None:
        started.set()
        await release.wait()
        if switch == "unsent":
            raise RuntimeError("Rejected before send")
        await submit(settings)

    monkeypatch.setattr(model, "_update_session_config", update)
    target = RealtimeAgent(
        name="Shipping", output_guardrails=[OutputGuardrail(guardrail_function=trip)]
    )
    source = target.clone(name="Returns", skills=[REFUND])
    runner = RealtimeRunner(
        source,
        model=model,
        config={
            "async_tool_calls": False,
            "guardrails_settings": {"debounce_text_length": 1},
        },
    )
    async with await runner.run() as session:
        await model._mark_response_created("old")
        await session.on_event(RealtimeModelTurnStartedEvent(response_id="old"))
        await session.on_event(read("old-read"))
        if switch == "early":
            release.set()
            await session.update_agent(target)
        await model._mark_response_done("old")
        await session.on_event(RealtimeModelTurnEndedEvent(response_id="old"))
        await model._mark_response_created("new")
        await session.on_event(RealtimeModelTurnStartedEvent(response_id="new"))
        submission = None
        try:
            if switch in ("pending", "unsent", "new_input"):
                submission = asyncio.create_task(session.update_agent(target))
                await asyncio.wait_for(started.wait(), 3)
            if switch == "new_input":
                await session.send_message("Check a different order")
            await session.on_event(
                RealtimeModelOutputTextDeltaEvent(item_id="x", response_id="new", delta="hello")
            )
            await asyncio.wait_for(asyncio.gather(*session._guardrail_tasks), 3)
        finally:
            release.set()
            if submission is not None:
                if switch == "unsent":
                    with pytest.raises(RuntimeError, match="Rejected before send"):
                        await submission
                else:
                    await submission
        if switch == "late":
            await session.update_agent(target)
        await model._mark_response_done("new")
        await session.on_event(RealtimeModelTurnEndedEvent(response_id="new"))
        await asyncio.wait_for(asyncio.gather(*model._response_create_tasks), 3)
        frames = [json.loads(call.args[0]) for call in socket.send.await_args_list]
        types = [frame["type"] for frame in frames]
        assert types.count("response.cancel") == 1
        assert types.count("response.create") == 1
        assert types[-1] == "response.create"
        messages = [
            frame["item"]["content"][0]["text"]
            for frame in frames
            if frame["type"] == "conversation.item.create" and frame["item"]["type"] == "message"
        ]
        if switch == "new_input":
            assert messages == ["Check a different order"]
        else:
            assert len(messages) == 1 and messages[0].startswith("guardrail triggered:")
