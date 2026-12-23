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
from agents.realtime.model import RealtimeModelConfig, RealtimeModelListener
from agents.realtime.model_events import RealtimeModelToolCallEvent
from agents.realtime.model_inputs import (
    RealtimeModelSendEvent,
    RealtimeModelSendRawMessage,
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


@pytest.mark.parametrize("handoff", [True, False])
async def test_late_call_never_uses_new_catalog(handoff: bool) -> None:
    from agents.components import SkillStore
    from agents.realtime.model_events import RealtimeModelTurnStartedEvent

    reads = []

    async def fetch(version: str) -> str:
        reads.append(version)
        return "---\nname: status\ndescription: Shipping\n---\nnew-marker"

    store = SkillStore(tenant="test", principal="user", authorize=lambda *_: True)
    shipping = store.defer(
        name="status", description="Shipping", origin="dispatch", revision="v1", fetch=fetch
    )
    target = RealtimeAgent(name="Shipping", skills=[shipping])
    source = RealtimeAgent(name="Returns", skills=[REFUND], handoffs=[target])
    model = ScriptedRealtimeModel(strict=False)
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    with store.activate():
        async with await runner.run() as session:
            await model.emit(RealtimeModelTurnStartedEvent(response_id="returns"))
            if handoff:
                await model.emit(
                    RealtimeModelToolCallEvent(
                        name="transfer_to_shipping", call_id="move", arguments="{}"
                    )
                )
            else:
                await session.update_agent(target)
            await model.emit(read("late"))
            assert reads == []
            stale = model.sent_events[-1]
            assert isinstance(stale, RealtimeModelSendToolOutput)
            assert not stale.start_response and "marker" not in stale.output
            await model.emit(RealtimeModelTurnStartedEvent(response_id="shipping"))
            await model.emit(read("fresh"))
            assert reads == ["v1"]
            fresh = model.sent_events[-1]
            assert isinstance(fresh, RealtimeModelSendToolOutput)
            assert fresh.start_response and "new-marker" in fresh.output


async def test_late_mcp_call_has_no_replacement_backend() -> None:
    from agents.realtime.model_events import RealtimeModelTurnStartedEvent
    from tests.mcp.helpers import FakeMCPServer

    first, second = FakeMCPServer(), FakeMCPServer()
    for server in (first, second):
        server.add_tool("lookup", {"type": "object"})
    source = RealtimeAgent(name="Returns", mcp_servers=[first])
    target = RealtimeAgent(name="Shipping", mcp_servers=[second])
    model = ScriptedRealtimeModel(strict=False)
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        await model.emit(RealtimeModelTurnStartedEvent(response_id="one"))
        await session.update_agent(target)
        await model.emit(RealtimeModelToolCallEvent(name="lookup", arguments="{}", call_id="stale"))
        assert not first.tool_calls and not second.tool_calls
        await model.emit(RealtimeModelTurnStartedEvent(response_id="two"))
        await model.emit(
            RealtimeModelToolCallEvent(name="lookup", arguments="{}", call_id="current")
        )
        assert second.tool_calls == ["lookup"]


async def test_ended_response_cannot_reach_a_plain_replacement() -> None:
    from agents.realtime.model_events import (
        RealtimeModelTurnEndedEvent,
        RealtimeModelTurnStartedEvent,
    )
    from tests.mcp.helpers import FakeMCPServer

    first = FakeMCPServer()
    first.add_tool("lookup", {"type": "object"})
    calls = []

    @tool
    def lookup() -> str:
        calls.append("local")
        return "new"

    model = ScriptedRealtimeModel(strict=False)
    source = RealtimeAgent(name="Returns", mcp_servers=[first])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        await model.emit(RealtimeModelTurnStartedEvent(response_id="one"))
        await session.update_agent(RealtimeAgent(name="Shipping", tools=[lookup]))
        await model.emit(RealtimeModelTurnEndedEvent(response_id="one"))
        late = RealtimeModelToolCallEvent(
            name="lookup", arguments="{}", call_id="stale", response_id="one"
        )
        await model.emit(late)
        stale = model.sent_events[-1]
        assert isinstance(stale, RealtimeModelSendToolOutput)
        assert not calls and not first.tool_calls and not stale.start_response
        await model.emit(RealtimeModelTurnStartedEvent(response_id="two"))
        await model.emit(late)
        await model.emit(
            RealtimeModelToolCallEvent(
                name="lookup", arguments="{}", call_id="fresh", response_id="two"
            )
        )
        assert calls == ["local"]


async def test_transport_rejects_an_unacknowledged_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise provider conversion, response ownership and actual outgoing frame selection.
    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()

    async def connect(options: Any) -> None:
        monkeypatch.setattr(model, "_websocket", socket)
        await model._update_session_config(options["initial_model_settings"])

    async def frame(kind: str, **fields: Any) -> None:
        await model._handle_ws_event({"type": kind, "event_id": kind, **fields})

    async def call(response: str, identifier: str) -> str:
        await frame(
            "response.output_item.done",
            response_id=response,
            output_index=0,
            item={
                "type": "function_call",
                "status": "completed",
                "id": "item_" + identifier,
                "name": "read_skill",
                "call_id": identifier,
                "arguments": read(identifier).arguments,
            },
        )
        payload = json.loads(socket.send.await_args_list[-1].args[0])
        assert payload["item"]["call_id"] == identifier
        return str(payload["item"]["output"])

    monkeypatch.setattr(model, "connect", connect)
    source = RealtimeAgent(name="Returns", skills=[REFUND])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        await frame("response.created", response={"id": "attached"})
        await frame("session.updated", session={"type": "realtime"})
        assert "marker" not in await call("attached", "initial")
        await frame("response.done", response={"id": "attached"})
        await frame("response.created", response={"id": "r1"})
        await session.update_agent(RealtimeAgent(name="Shipping", plugins=[DELIVERY]))
        assert "marker" not in await call("r1", "late")
        await frame("response.done", response={"id": "r1"})
        await frame("response.created", response={"id": "r2"})
        await frame("session.updated", session={"type": "realtime"})
        assert "marker" not in await call("r2", "early")
        await frame("response.done", response={"id": "r2"})
        await frame("response.created", response={"id": "r3"})
        assert "marker" not in await call("r1", "wrong")
        assert "new-marker" in await call("r3", "fresh")
        await frame("response.done", response={"id": "r3"})
        await asyncio.gather(*model._response_create_tasks)
        assert (
            sum(
                json.loads(c.args[0])["type"] == "response.create"
                for c in socket.send.await_args_list
            )
            == 1
        )


async def test_tracing_update_does_not_supersede_the_initial_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only a socket double can interleave the initial tool and tracing acknowledgements.
    from agents.tracing import get_trace_provider

    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()
    monkeypatch.setattr(get_trace_provider(), "is_disabled", lambda: False)
    calls = []

    @tool
    def lookup() -> str:
        calls.append("lookup")
        return "ok"

    async def frame(kind: str, **fields: Any) -> None:
        await model._handle_ws_event({"type": kind, "event_id": kind, **fields})

    monkeypatch.setattr(model, "_create_websocket_connection", AsyncMock(return_value=socket))
    runner = RealtimeRunner(
        RealtimeAgent(name="Desk", tools=[lookup]), model=model, config={"async_tool_calls": False}
    )
    async with await runner.run(model_config={"api_key": "synthetic-key"}) as session:
        await session.send_message("check")
        await frame("session.created", session={"type": "realtime", "model": "gpt-realtime"})
        writes = [json.loads(c.args[0]) for c in socket.send.await_args_list]
        assert "tracing" in writes[-1]["session"]
        await frame("session.updated", session={"type": "realtime"})
        await frame("response.created", response={"id": "first"})
        await frame("session.updated", session={"type": "realtime"})
        await frame(
            "response.output_item.done",
            response_id="first",
            output_index=0,
            item={
                "type": "function_call",
                "status": "completed",
                "name": "lookup",
                "id": "lookup-item",
                "call_id": "call",
                "arguments": "{}",
            },
        )
        await frame("response.done", response={"id": "first"})
        await asyncio.gather(*model._response_create_tasks)
        assert calls == ["lookup"]


@pytest.mark.parametrize(
    "rejected",
    ["catalog", "tracing", "replacement", "unrelated", "unidentified", "listener", "raw"],
)
async def test_settings_errors_do_not_confirm_another_write(
    monkeypatch: pytest.MonkeyPatch, rejected: str
) -> None:
    # A socket double exposes the client IDs and the independent server acknowledgement IDs.
    from agents.tracing import get_trace_provider

    model = OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()
    monkeypatch.setattr(get_trace_provider(), "is_disabled", lambda: False)
    monkeypatch.setattr(model, "_create_websocket_connection", AsyncMock(return_value=socket))

    async def frame(kind: str, **fields: Any) -> None:
        await model._handle_ws_event({"type": kind, "event_id": "server", **fields})

    def updates() -> list[str]:
        frames = [json.loads(c.args[0]) for c in socket.send.await_args_list]
        return [w["event_id"] for w in frames if w["type"] == "session.update"]

    async def settle(identifier: str | None, *, fail: bool = False) -> None:
        if fail:
            await frame(
                "error",
                error={
                    "type": "invalid_request_error",
                    "message": "Rejected",
                    "event_id": identifier,
                },
            )
        else:
            await frame("session.updated", session={"type": "realtime"})

    async def call(name: str) -> str:
        await frame("response.created", response={"id": name})
        await frame(
            "response.output_item.done",
            response_id=name,
            output_index=0,
            item={
                "type": "function_call",
                "status": "completed",
                "id": "item_" + name,
                "name": "read_skill",
                "call_id": "call_" + name,
                "arguments": read(name).arguments,
            },
        )
        item = json.loads(socket.send.await_args_list[-1].args[0])["item"]
        assert item["call_id"] == "call_" + name
        await frame("response.done", response={"id": name})
        await asyncio.gather(*model._response_create_tasks)
        return str(item["output"])

    source = RealtimeAgent(name="Returns", skills=[REFUND])
    target = RealtimeAgent(name="Shipping", plugins=[DELIVERY])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    config: RealtimeModelConfig = {"api_key": "synthetic-key", "call_id": "synthetic-call"}
    async with await runner.run(model_config=config) as session:
        await frame("session.created", session={"type": "realtime", "model": "gpt-realtime"})
        catalog, tracing = updates()
        assert catalog and tracing and catalog != tracing
        if rejected == "raw":
            raw = RealtimeModelSendRawMessage(
                message={
                    "type": "session.update",
                    "other_data": {
                        "session": {"type": "realtime", "instructions": "Be brief."},
                        "event_id": "client-7",
                    },
                }
            )
            await model.send_event(raw)
            assert updates() == [catalog, tracing, "client-7"]
            with pytest.raises(UserError, match="event_id"):
                await model.send_event(raw)
            assert updates() == [catalog, tracing, "client-7"]
        if rejected == "unrelated":
            await settle("other-request", fail=True)
        if rejected == "listener":

            class Listener(RealtimeModelListener):
                async def on_event(self, event: Any) -> None:
                    if event.type == "raw_server_event" and event.data["type"] == "error":
                        raise RuntimeError("Observer failed")

            model.add_listener(Listener())
            # The native socket reader reports a listener error and continues with the next frame.
            with pytest.raises(RuntimeError, match="Observer failed"):
                await settle(catalog, fail=True)
        else:
            await settle(
                None if rejected == "unidentified" else catalog,
                fail=rejected in ("catalog", "unidentified"),
            )
        await settle(tracing, fail=rejected == "tracing")
        if rejected == "raw":
            await settle("client-7", fail=True)
        assert ("old-marker" in await call("first")) == (
            rejected not in ("catalog", "unidentified", "listener")
        )
        await session.update_agent(target)
        await settle(updates()[-1], fail=rejected == "replacement")
        assert ("new-marker" in await call("next")) == (
            rejected not in ("replacement", "unidentified")
        )
        if rejected == "replacement":
            await session.update_agent(target)
            await settle(updates()[-1])
            assert "new-marker" in await call("retry")
        assert len(set(updates())) == len(updates())
    if rejected == "unidentified":
        async with await runner.run(model_config=config):
            await settle(updates()[-1])
            assert "old-marker" in await call("reconnected")


@pytest.mark.parametrize("connection", ["listener", "sip", "url"])
async def test_missing_turn_does_not_enable_plain_replacement(
    monkeypatch: pytest.MonkeyPatch, connection: str
) -> None:
    # Only the native wire can miss a turn start at attachment or during raw event delivery.
    model = OpenAIRealtimeSIPModel() if connection == "sip" else OpenAIRealtimeWebSocketModel()
    socket = AsyncMock()
    monkeypatch.setattr(model, "_create_websocket_connection", AsyncMock(return_value=socket))
    calls: list[str] = []

    @tool
    def read_skill(skill_name: str) -> str:
        calls.append(skill_name)
        return "replacement"

    class Listener(RealtimeModelListener):
        async def on_event(self, event: Any) -> None:
            if event.type == "raw_server_event" and event.data["type"] == "response.created":
                raise RuntimeError("Observer failed")

    async def frame(kind: str, **fields: Any) -> None:
        await model._handle_ws_event({"type": kind, "event_id": kind, **fields})

    async def call(response: str) -> None:
        await frame(
            "response.output_item.done",
            response_id=response,
            output_index=0,
            item={
                "type": "function_call",
                "status": "completed",
                "id": "item_" + response,
                "name": "read_skill",
                "call_id": response,
                "arguments": read(response).arguments,
            },
        )
        await frame("response.done", response={"id": response})
        await asyncio.gather(*model._response_create_tasks)

    source = RealtimeAgent(name="Returns", skills=[REFUND])
    runner = RealtimeRunner(source, model=model, config={"async_tool_calls": False})
    config: RealtimeModelConfig = {"api_key": "synthetic-key"}
    if connection == "sip":
        config["call_id"] = "existing-call"
    elif connection == "url":
        config["url"] = "wss://api.openai.com/v1/realtime?call_id=existing-call"
    async with await runner.run(model_config=config) as session:
        await frame("session.updated", session={"type": "realtime"})
        if connection == "listener":
            listener = Listener()
            model.add_listener(listener)
            with pytest.raises(RuntimeError, match="Observer failed"):
                await frame("response.created", response={"id": "old"})
            model.remove_listener(listener)
        await session.update_agent(RealtimeAgent(name="Next", tools=[read_skill]))
        await frame("session.updated", session={"type": "realtime"})
        await call("old")
        await call("old")
        assert calls == []
        assert not any(
            json.loads(c.args[0])["type"] == "response.create" for c in socket.send.await_args_list
        )
        assert "superseded" in json.loads(socket.send.await_args_list[-1].args[0])["item"]["output"]
        await frame("response.created", response={"id": "new"})
        await call("new")
        assert calls == ["status"]


async def test_resource_selection_does_not_follow_a_name_to_a_new_package() -> None:
    from tests.components.test_distribution import BODY, bundle

    def agent(value: str) -> RealtimeAgent[None]:
        skill = Skill.from_zip(bundle({"SKILL.md": BODY, "references/a.txt": value}))
        return RealtimeAgent(name="Desk", skills=[skill])

    def resource(call_id: str) -> RealtimeModelToolCallEvent:
        return RealtimeModelToolCallEvent(
            name="read_skill_resource",
            arguments=json.dumps({"skill_name": "status", "path": "references/a.txt", "offset": 0}),
            call_id=call_id,
            id="item_" + call_id,
        )

    model = ScriptedRealtimeModel(strict=False)
    runner = RealtimeRunner(agent("old"), model=model, config={"async_tool_calls": False})
    async with await runner.run() as session:
        await model.emit(read("first"), resource("current"))
        await session.update_agent(agent("new"))
        await model.emit(resource("stale"), read("second"), resource("updated"))
        outputs = [
            event.output
            for event in model.sent_events
            if isinstance(event, RealtimeModelSendToolOutput)
        ]
        assert '"old"' in outputs[1] and "Unknown package" in outputs[2] and '"new"' in outputs[4]


@pytest.mark.parametrize("finish_old_first", [False, True])
async def test_late_read_cannot_replace_a_new_agent_selection(finish_old_first: bool) -> None:
    from agents.components import SkillStore
    from tests.components.test_distribution import BODY, bundle

    started, release = asyncio.Event(), asyncio.Event()

    async def fetch(version: str) -> str:
        started.set()
        await release.wait()
        return BODY

    path = "references/a.txt"
    store = SkillStore(tenant="test", principal="user", authorize=lambda *_: True)
    old = store.defer(
        name="status",
        description="Check refunds",
        origin="orders",
        revision="1",
        fetch=fetch,
        resources={path: b"old"},
    )
    new = Skill.from_zip(bundle({"SKILL.md": BODY, path: "new"}))
    model = ScriptedRealtimeModel(strict=False)
    runner = RealtimeRunner(
        RealtimeAgent(name="Old", skills=[old]), model=model, config={"async_tool_calls": False}
    )
    with store.activate():
        async with await runner.run() as session:
            task = asyncio.create_task(session.on_event(read("old")))
            try:
                await asyncio.wait_for(started.wait(), 3)
                await session.update_agent(RealtimeAgent(name="Next", skills=[new]))
                if not finish_old_first:
                    await model.emit(read("fresh"))
            finally:
                release.set()
                await task
            if finish_old_first:
                await model.emit(read("fresh"))
            await model.emit(
                RealtimeModelToolCallEvent(
                    name="read_skill_resource",
                    call_id="file",
                    id="item_file",
                    arguments=json.dumps({"skill_name": "status", "path": path, "offset": 0}),
                )
            )
            results = {
                e.tool_call.call_id: e.output
                for e in model.sent_events
                if isinstance(e, RealtimeModelSendToolOutput)
            }
            assert BODY not in results.get("old", "")
            assert BODY in results["fresh"]
            assert '"new"' in results["file"]
